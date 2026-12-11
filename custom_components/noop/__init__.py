"""NOOP: receive daily scores, sleep sessions and workouts pushed by the NOOP app.

NOOP (an offline companion app for WHOOP straps) can export data one way to an endpoint the user owns
(its "self-hosted push", protocol 1.0). This integration is that endpoint: it serves the protocol at
``/api/noop_push``, persists what it receives, and exposes it as sensors. It never sends health data
to the phone beyond protocol acknowledgements.

Separately, and only when the user turns it on in the app, ``/api/noop_push/alarm`` keeps the strap's
alarm in sync both ways so it can be edited here (see alarm.py).
"""

from __future__ import annotations

import asyncio
import copy
import hmac
import json
import logging
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .alarm import MAX_BODY as ALARM_MAX_BODY, AlarmBook
from .const import (
    ALARM_PATH,
    ALARM_STORAGE_KEY,
    API_PATH,
    CONF_TOKEN,
    DOMAIN,
    SIGNAL_ALARM_UPDATED,
    SIGNAL_DATA_UPDATED,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .receiver import MAX_DECODED_BYTES, ProtocolError, Receiver, decode_entity

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SWITCH, Platform.TIME]
# Decoded bound plus the 64 KiB allowance the protocol gives gzip framing.
MAX_WIRE_BYTES = MAX_DECODED_BYTES + 64 * 1024

type NoopConfigEntry = ConfigEntry[NoopRuntime]


@dataclass
class NoopRuntime:
    """Per-entry runtime state shared by the HTTP view and the sensor platform."""

    token: str
    receiver: Receiver
    store: Store
    alarms: AlarmBook
    alarm_store: Store
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def save_alarms(self) -> None:
        await self.alarm_store.async_save(self.alarms.state)


async def async_setup_entry(hass: HomeAssistant, entry: NoopConfigEntry) -> bool:
    """Set up NOOP from a config entry."""
    store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}")
    state = await store.async_load()
    receiver = Receiver(state)
    if state is None:
        await store.async_save(receiver.state)
    alarm_store: Store = Store(hass, STORAGE_VERSION, f"{ALARM_STORAGE_KEY}.{entry.entry_id}")
    alarms = AlarmBook(await alarm_store.async_load())
    entry.runtime_data = NoopRuntime(token=entry.data[CONF_TOKEN], receiver=receiver, store=store,
                                     alarms=alarms, alarm_store=alarm_store)

    if not hass.data.get(DOMAIN, {}).get("view_registered"):
        hass.http.register_view(NoopPushView())
        hass.http.register_view(NoopAlarmView())
        hass.data.setdefault(DOMAIN, {})["view_registered"] = True

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NoopConfigEntry) -> bool:
    """Unload a config entry. The view stays registered but answers 404 without a loaded entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored data when the integration is removed."""
    await Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}").async_remove()
    await Store(hass, STORAGE_VERSION, f"{ALARM_STORAGE_KEY}.{entry.entry_id}").async_remove()


@callback
def _loaded_runtime(hass: HomeAssistant) -> NoopRuntime | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data
    return None


def _error(err: ProtocolError) -> web.Response:
    return web.json_response(err.body(), status=err.status)


def _runtime_or_error(request: web.Request) -> NoopRuntime | web.Response:
    runtime = _loaded_runtime(request.app["hass"])
    if runtime is None:
        return _error(ProtocolError(HTTPStatus.NOT_FOUND, "not_configured"))
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if not (scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), runtime.token.encode())):
        return _error(ProtocolError(HTTPStatus.UNAUTHORIZED, "unauthorized"))
    return runtime


class NoopPushView(HomeAssistantView):
    """The protocol endpoint. Authenticated with the integration's own bearer token, not an HA login."""

    url = API_PATH
    name = "api:noop_push"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        """Capabilities. Opens no data."""
        runtime = _runtime_or_error(request)
        if isinstance(runtime, web.Response):
            return runtime
        try:
            caps = runtime.receiver.capabilities(request.headers.get("NOOP-Push-Accept-Version"))
        except ProtocolError as err:
            return _error(err)
        return web.json_response(caps)

    async def post(self, request: web.Request) -> web.Response:
        """One batch: validate, apply, persist, then acknowledge."""
        hass: HomeAssistant = request.app["hass"]
        runtime = _runtime_or_error(request)
        if isinstance(runtime, web.Response):
            return runtime
        if request.content_length is not None and request.content_length > MAX_WIRE_BYTES:
            return _error(ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large"))
        content_type = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/x-ndjson":
            return _error(ProtocolError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type"))
        try:
            raw = await request.read()
            if len(raw) > MAX_WIRE_BYTES:
                raise ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large")
            encoding = request.headers.get("Content-Encoding")
            # aiohttp already inflates a gzip request body before the view sees it; only decode here if
            # the bytes still carry the gzip magic number. NDJSON never starts with 0x1f.
            if (encoding or "").strip().lower() == "gzip" and raw[:2] != b"\x1f\x8b":
                encoding = None
            decoded = decode_entity(raw, encoding)
        except ProtocolError as err:
            return _error(err)

        async with runtime.lock:
            before = copy.deepcopy(runtime.receiver.state)
            try:
                ack, changed = runtime.receiver.handle_batch(decoded)
            except ProtocolError as err:
                _LOGGER.debug("Rejected NOOP batch: %s", err)
                return _error(err)
            try:
                # Durable before acknowledging, as the protocol requires.
                await runtime.store.async_save(runtime.receiver.state)
            except Exception:  # noqa: BLE001 - report as a retryable receiver failure
                runtime.receiver.state.clear()
                runtime.receiver.state.update(before)
                _LOGGER.exception("Could not persist NOOP data")
                return _error(ProtocolError(HTTPStatus.SERVICE_UNAVAILABLE, "storage_unavailable"))
        if changed:
            async_dispatcher_send(hass, SIGNAL_DATA_UPDATED, changed)
        return web.json_response(ack)


class NoopAlarmView(HomeAssistantView):
    """Strap-alarm sync: the phone posts what it has, and gets back what it should run."""

    url = ALARM_PATH
    name = "api:noop_push:alarm"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        runtime = _runtime_or_error(request)
        if isinstance(runtime, web.Response):
            return runtime
        if request.content_length is not None and request.content_length > ALARM_MAX_BODY:
            return _error(ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large"))
        content_type = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _error(ProtocolError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type"))
        raw = await request.read()
        if len(raw) > ALARM_MAX_BODY:
            return _error(ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large"))
        try:
            body = json.loads(raw)
        except ValueError:
            return _error(ProtocolError(HTTPStatus.BAD_REQUEST, "malformed_json"))
        async with runtime.lock:
            before = copy.deepcopy(runtime.alarms.state)
            try:
                response = runtime.alarms.sync(body)
            except ProtocolError as err:
                return _error(err)
            try:
                await runtime.save_alarms()
            except Exception:  # noqa: BLE001
                runtime.alarms.state.clear()
                runtime.alarms.state.update(before)
                _LOGGER.exception("Could not persist the NOOP alarm")
                return _error(ProtocolError(HTTPStatus.SERVICE_UNAVAILABLE, "storage_unavailable"))
        async_dispatcher_send(hass, SIGNAL_ALARM_UPDATED, body["sourceId"])
        return web.json_response(response)


def runtime_rows(runtime: NoopRuntime) -> dict[str, Any]:
    """The receiver's stored rows, keyed by scope."""
    return runtime.receiver.state.get("rows", {})

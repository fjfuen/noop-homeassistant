"""Shared plumbing for the alarm entities (switches, time, next-alarm sensor)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import Entity

from . import NoopConfigEntry, NoopRuntime
from .const import DOMAIN, SIGNAL_ALARM_UPDATED

# Calendar weekday numbers (1 = Sunday) in display order, starting Monday.
WEEKDAYS: list[tuple[int, str]] = [(2, "monday"), (3, "tuesday"), (4, "wednesday"), (5, "thursday"),
                                   (6, "friday"), (7, "saturday"), (1, "sunday")]


def device_info(source: str) -> DeviceInfo:
    """The same device the WHOOP sensors of this phone live on (sensor.Strap with the "whoop" group)."""
    return DeviceInfo(identifiers={(DOMAIN, f"{source}_whoop")}, name=f"NOOP WHOOP ({source[:4]})",
                      manufacturer="NOOP", model="WHOOP strap via NOOP")


class NoopAlarmEntity(Entity):
    """Base for one alarm setting of one phone."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, runtime: NoopRuntime, source: str, key: str) -> None:
        self._runtime = runtime
        self._source = source
        self._attr_unique_id = f"{source}_whoop_{key}"
        self._attr_translation_key = key
        self._attr_device_info = device_info(source)

    @property
    def phone(self) -> dict[str, Any]:
        return self._runtime.alarms.phones[self._source]

    @property
    def alarm(self) -> dict[str, Any]:
        return self.phone["alarm"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"waiting_for_phone": self._runtime.alarms.pending(self._source)}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_ALARM_UPDATED, self._on_update))

    @callback
    def _on_update(self, source: str) -> None:
        if source == self._source:
            self.async_write_ha_state()

    async def _edit(self, **changes: Any) -> None:
        async with self._runtime.lock:
            try:
                self._runtime.alarms.edit(self._source, **changes)
            except Exception as err:  # noqa: BLE001 - ProtocolError from validation
                raise HomeAssistantError(f"Invalid alarm setting: {err}") from err
            await self._runtime.save_alarms()
        async_dispatcher_send(self.hass, SIGNAL_ALARM_UPDATED, self._source)


def setup_alarm_platform(hass: HomeAssistant, entry: NoopConfigEntry, add: Callable[[Iterable[Entity]], None],
                         build: Callable[[NoopRuntime, str], Iterable[Entity]]) -> None:
    """Add ``build(runtime, source)`` for every phone with an alarm document, now and as phones appear."""
    runtime = entry.runtime_data
    added: set[str] = set()

    @callback
    def add_new(_source: str | None = None) -> None:
        new = sorted(set(runtime.alarms.phones) - added)
        if new:
            added.update(new)
            add(entity for source in new for entity in build(runtime, source))

    add_new()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_ALARM_UPDATED, add_new))

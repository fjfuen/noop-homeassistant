"""Config flow for NOOP: generates the access token the phone uses and shows where to send."""

from __future__ import annotations

import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import API_PATH, CONF_TOKEN, DOMAIN


def _endpoint(hass: HomeAssistant) -> str:
    try:
        base = get_url(hass, prefer_external=True, allow_internal=True)
    except NoURLAvailableError:
        base = "https://<your-home-assistant>"
    return base.rstrip("/") + API_PATH


def _new_token() -> str:
    return secrets.token_urlsafe(32)


class NoopConfigFlow(ConfigFlow, domain=DOMAIN):
    """Single instance; any number of phones and straps share it."""

    VERSION = 1

    def __init__(self) -> None:
        self._token = _new_token()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="NOOP", data={CONF_TOKEN: self._token})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({}),
            description_placeholders={"url": _endpoint(self.hass), "token": self._token},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return NoopOptionsFlow()


class NoopOptionsFlow(OptionsFlow):
    """Show the endpoint and token again, or replace the token."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if user_input.get("regenerate_token"):
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data={**self.config_entry.data, CONF_TOKEN: _new_token()}
                )
                self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Optional("regenerate_token", default=False): bool}),
            description_placeholders={"url": _endpoint(self.hass), "token": self.config_entry.data[CONF_TOKEN]},
        )

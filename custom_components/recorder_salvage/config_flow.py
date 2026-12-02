"""Config flow: where to keep the snapshot and when to take it."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.selector import TextSelector, TimeSelector

from .const import CONF_SNAPSHOT_DIR, CONF_SNAPSHOT_TIME, DEFAULT_SNAPSHOT_TIME, DOMAIN


def _schema(hass: HomeAssistant, defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_SNAPSHOT_DIR,
                # .cache is excluded from Home Assistant backups, which hold the database already.
                default=defaults.get(CONF_SNAPSHOT_DIR, hass.config.path(".cache", DOMAIN)),
            ): TextSelector(),
            vol.Required(
                CONF_SNAPSHOT_TIME,
                default=defaults.get(CONF_SNAPSHOT_TIME, DEFAULT_SNAPSHOT_TIME),
            ): TimeSelector(),
        }
    )


class RecorderSalvageConfigFlow(ConfigFlow, domain=DOMAIN):
    """Single instance setup."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if not get_instance(self.hass).db_url.startswith("sqlite:///"):
            return self.async_abort(reason="not_sqlite")
        if user_input is not None:
            return self.async_create_entry(title="Recorder Salvage", data={}, options=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema(self.hass, {}))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return RecorderSalvageOptionsFlow()


class RecorderSalvageOptionsFlow(OptionsFlow):
    """Change the snapshot folder or time."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init", data_schema=_schema(self.hass, dict(self.config_entry.options))
        )

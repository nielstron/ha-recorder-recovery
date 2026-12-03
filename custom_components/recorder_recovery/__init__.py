"""Recorder Recovery: a daily snapshot of the recorder database, and a recovery after corruption."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components.recorder.util import dburl_to_path
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .manager import RecoveryManager

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type RecoveryConfigEntry = ConfigEntry[RecoveryManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the take_snapshot action."""

    async def take_snapshot(call: ServiceCall) -> None:
        manager: RecoveryManager = hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data
        await manager.async_snapshot()

    hass.services.async_register(DOMAIN, "take_snapshot", take_snapshot)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RecoveryConfigEntry) -> bool:
    """Start the snapshot schedule and the corruption watch."""
    db = Path(dburl_to_path(get_instance(hass).db_url)).resolve()
    manager = RecoveryManager(hass, entry, db)
    entry.runtime_data = manager
    await manager.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RecoveryConfigEntry) -> bool:
    """Stop the timers; the stored state and the files stay."""
    return True


async def _async_reload(hass: HomeAssistant, entry: RecoveryConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)

"""Repair flows: salvage a corrupt database, and clean up after checking the history."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .const import DOMAIN, ISSUE_CLEANUP, ISSUE_SALVAGE
from .manager import SalvageManager, local_time

_LOGGER = logging.getLogger(__name__)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    manager: SalvageManager = hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data
    if issue_id == ISSUE_SALVAGE:
        return SalvageFlow(manager)
    if issue_id == ISSUE_CLEANUP:
        return CleanupFlow(manager)
    raise ValueError(issue_id)


class SalvageFlow(RepairsFlow):
    """Recover the corrupt database, fill gaps from the snapshot, then restart to swap it in."""

    def __init__(self, manager: SalvageManager) -> None:
        self.manager = manager
        self.task: asyncio.Task | None = None
        self.summary: dict = {}
        self.error = ""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_show_menu(step_id="init", menu_options=["confirm", "discard"])

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return await self.async_step_prepare()
        incident = self.manager.incident
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "moved": local_time(incident["moved"]),
                "snapshot": incident["frozen_snapshot"] or "none",
            },
        )

    async def async_step_prepare(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if self.task is None:
            self.task = self.hass.async_create_task(self.manager.async_prepare())
        if not self.task.done():
            return self.async_show_progress(
                step_id="prepare", progress_action="prepare", progress_task=self.task
            )
        try:
            self.summary = self.task.result()
        except Exception as err:  # shown to the user in the failed step
            _LOGGER.exception("Salvage failed")
            self.error = f"{type(err).__name__}: {err}"
            return self.async_show_progress_done(next_step_id="failed")
        return self.async_show_progress_done(next_step_id="restart")

    async def async_step_restart(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self.hass.async_create_task(
                self.hass.services.async_call("homeassistant", "restart")
            )
            return self.async_create_entry(data={})
        s = self.summary
        return self.async_show_form(
            step_id="restart",
            data_schema=vol.Schema({}),
            description_placeholders={
                "states": str(s["states"]),
                "first": str(s["first_state"]),
                "last": str(s["last_state"]),
                "statistics": str(s["statistics"]),
                "from_snapshot": ", ".join(f"{k}: {v}" for k, v in s["from_snapshot"].items())
                or "nothing",
                "lost_and_found": str(s["lost_and_found"]),
            },
        )

    async def async_step_failed(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_abort(reason="failed", description_placeholders={"error": self.error})

    async def async_step_discard(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            await self.manager.async_discard()
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="discard", data_schema=vol.Schema({}))


class CleanupFlow(RepairsFlow):
    """Delete the kept snapshot, the corrupt files and the replaced database."""

    def __init__(self, manager: SalvageManager) -> None:
        self.manager = manager

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        # The repairs manager passes {"issue_id": ...} as user_input here: never act on it.
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            await self.manager.async_cleanup()
            return self.async_create_entry(data={})
        incident = self.manager.incident
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "files": "\n".join(
                    f"- `{p}`"
                    for p in [incident["frozen_snapshot"], *incident["aside"]]
                    if p
                ),
            },
        )

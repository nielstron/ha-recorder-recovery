"""Repair flows: recover a corrupt database, and clean up after checking the history."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .const import DOMAIN, ISSUE_CLEANUP, ISSUE_RECOVER
from .manager import RecoveryManager, local_time

_LOGGER = logging.getLogger(__name__)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    manager: RecoveryManager = hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data
    if issue_id == ISSUE_RECOVER:
        return RecoveryFlow(manager)
    if issue_id == ISSUE_CLEANUP:
        return CleanupFlow(manager)
    raise ValueError(issue_id)


class RecoveryFlow(RepairsFlow):
    """Rebuild the history from the snapshot and the corrupt database, then restart to swap it in."""

    def __init__(self, manager: RecoveryManager) -> None:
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
                "plan": _plan(self.hass.config.config_dir, incident["frozen_snapshot"]),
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
            _LOGGER.exception("Recovery failed")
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
                "first": _minutes(s["first_state"]),
                "last": _minutes(s["last_state"]),
                "statistics": str(s["statistics"]),
                "sources": _sources(s),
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

    def __init__(self, manager: RecoveryManager) -> None:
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
                "files": _file_list(
                    self.hass.config.config_dir,
                    [p for p in [incident["frozen_snapshot"], *incident["aside"]] if p],
                ),
            },
        )


def _plan(config_dir: str, snapshot: str | None) -> str:
    """How the rebuilt database is put together, for the confirm step."""
    if snapshot is None:
        return (
            "from the corrupt database alone, read with SQLite's recover extension (there is "
            "no snapshot from before the corruption)"
        )
    shown = os.path.relpath(snapshot, config_dir) if snapshot.startswith(config_dir + os.sep) else snapshot
    return (
        f"with everything up to the snapshot taken before the corruption (`{shown}`) from that "
        "snapshot, and the rows written after it from the corrupt database, read with SQLite's "
        "recover extension"
    )


def _file_list(config_dir: str, paths: list[str]) -> str:
    """Markdown list of the files, relative to the config directory, one line per database."""
    mains: dict[str, bool] = {}
    for path in paths:
        main = re.sub(r"\.db-(?:wal|shm)(?=\.|$)", ".db", path)
        mains[main] = mains.get(main, False) or main != path
    lines = []
    for main, sidecars in mains.items():
        shown = os.path.relpath(main, config_dir) if main.startswith(config_dir + os.sep) else main
        lines.append(f"- `{shown}`" + (" with its `-wal` and `-shm` files" if sidecars else ""))
    return "\n".join(lines)


def _minutes(iso: str | None) -> str:
    return iso[:16].replace("T", " ") if iso else "-"


def _sources(s: dict) -> str:
    """Where the rows of the rebuilt database come from, as a Markdown list."""
    if s["base"] == "recovered":
        return "- No usable snapshot: everything comes from the recovered corrupt database."
    if "since_snapshot" not in s:
        return "- The corrupt database is gone: everything comes from the snapshot."
    since = ", ".join(f"{k} {v}" for k, v in s["since_snapshot"].items()) or "none"
    return (
        f"- Up to {_minutes(s['snapshot_until'])}: the snapshot. It brings back "
        f"{s['restored_from_snapshot']} rows the corrupt database no longer had: destroyed "
        "by the corruption, or purged after the snapshot (the next purge removes those again).\n"
        f"- From then until the corruption: rows recovered from the corrupt database ({since}).\n"
        f"- Recovered rows that disagreed with the snapshot, ignored: {s['differing']}."
    )

"""Keeps the daily snapshot and drives a recovery after the recorder moved its database away."""

from __future__ import annotations

import asyncio
from datetime import datetime, time
import logging
from pathlib import Path
import shutil

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import database
from .const import (
    CONF_SNAPSHOT_DIR,
    CONF_SNAPSHOT_TIME,
    CONF_SNAPSHOTS_KEPT,
    DEFAULT_SNAPSHOTS_KEPT,
    DETECTED,
    DOMAIN,
    FIRST_SNAPSHOT_DELAY,
    ISSUE_CLEANUP,
    ISSUE_RECOVER,
    ISSUE_SNAPSHOT_CORRUPT,
    PREPARED,
    SCAN_INTERVAL,
    SWAPPED,
    WORK_DIR,
)

_LOGGER = logging.getLogger(__name__)
STORAGE_VERSION = 1


def local_time(moved: str) -> str:
    """Show the move time of a corrupt database in the user's time zone."""
    return dt_util.as_local(database.moved_at(moved)).strftime("%Y-%m-%d %H:%M:%S")


def _kept_sentence(taken: list[str | None]) -> str:
    """What the corrupt-database issue says about the snapshots."""
    if last := next((t for t in taken if t), None):
        when = dt_util.as_local(datetime.fromisoformat(last)).strftime("%Y-%m-%d %H:%M")
        return f"The last good snapshot ({when}) is kept and is not replaced while this lasts. "
    return "No snapshot is kept, so a recovery will use the corrupt database alone. "


class RecoveryManager:
    """State machine: normal -> detected -> prepared -> swapped -> (cleanup) normal.

    Stored data:
      snapshots_taken: start times (ISO) of the snapshots, newest first, aligned with
        database.snapshot_path indices; None where that snapshot is missing
      ignored: move times of corrupt databases the user chose not to recover
      incident: None or {moved, frozen_snapshot, status, summary, aside}
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, db: Path) -> None:
        self.hass = hass
        self.entry = entry
        self.db = db
        self.snapshot_dir = Path(entry.options[CONF_SNAPSHOT_DIR])
        self.keep = int(entry.options.get(CONF_SNAPSHOTS_KEPT, DEFAULT_SNAPSHOTS_KEPT))
        # Same file system as the database, so the final swap is a rename.
        self.work = Path(hass.config.path(".cache", WORK_DIR))
        self.store: Store[dict] = Store(hass, STORAGE_VERSION, DOMAIN)
        self.data: dict = {}
        self.lock = asyncio.Lock()

    @property
    def incident(self) -> dict | None:
        return self.data["incident"]

    async def async_start(self) -> None:
        self.data = await self.store.async_load() or {
            "snapshots_taken": [],
            "ignored": [],
            "incident": None,
        }
        if self.incident and self.incident["status"] == PREPARED:
            _LOGGER.warning(
                "The rebuilt database was not swapped in at the last shutdown; prepare it again"
            )
            self.incident["status"] = DETECTED
            await self.store.async_save(self.data)
        self._async_update_issues()
        await self.async_scan()

        entry = self.entry
        entry.async_on_unload(
            async_track_time_interval(self.hass, self._async_scan_tick, SCAN_INTERVAL)
        )
        entry.async_on_unload(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, self._async_on_close)
        )
        if self.keep == 0:
            # No snapshots: the daily run only checks the live database, and a recovery
            # uses the corrupt database alone.
            await self.hass.async_add_executor_job(database.remove_snapshots, self.snapshot_dir)
            self.data["snapshots_taken"] = []
            await self.store.async_save(self.data)
        at = time.fromisoformat(entry.options[CONF_SNAPSHOT_TIME])
        entry.async_on_unload(
            async_track_time_change(
                self.hass,
                self._async_snapshot_tick,
                hour=at.hour,
                minute=at.minute,
                second=at.second,
            )
        )
        if self.keep and not any(self.data["snapshots_taken"]):
            entry.async_on_unload(async_at_started(self.hass, self._async_schedule_first))

    @callback
    def _async_schedule_first(self, hass: HomeAssistant) -> None:
        self.entry.async_on_unload(
            async_call_later(hass, FIRST_SNAPSHOT_DELAY, self._async_snapshot_tick)
        )

    async def _async_scan_tick(self, _now: datetime) -> None:
        await self.async_scan()

    async def _async_snapshot_tick(self, _now: datetime) -> None:
        await self.async_snapshot()

    async def async_scan(self) -> None:
        """Open an incident when the recorder has moved a corrupt database away."""
        async with self.lock:
            if self.incident:
                return
            found = await self.hass.async_add_executor_job(
                database.find_corrupt_databases, self.db
            )
            new = sorted(m for m in found if m not in self.data["ignored"])
            if not new:
                return
            moved = new[-1]
            # Older sets than the newest one predate the last good database; leave those to
            # the recorder's own repair issue.
            self.data["ignored"].extend(new[:-1])
            # Keep the newest snapshot from before the move out of the rotation.
            frozen = None
            taken = self.data["snapshots_taken"]
            for index, when in enumerate(taken):
                path = database.snapshot_path(self.snapshot_dir, index)
                if when and datetime.fromisoformat(when) < database.moved_at(moved):
                    if await self.hass.async_add_executor_job(path.exists):
                        stamp = database.moved_at(moved).strftime("%Y%m%dT%H%M%SZ")
                        frozen = self.snapshot_dir / f"snapshot-before-{stamp}.db"
                        await self.hass.async_add_executor_job(path.rename, frozen)
                        taken[index] = None
                        break
            _LOGGER.error(
                "The recorder moved a corrupt database away at %s; kept snapshot: %s",
                moved,
                frozen,
            )
            self.data["incident"] = {
                "moved": moved,
                "frozen_snapshot": frozen and str(frozen),
                "status": DETECTED,
                "summary": None,
                "aside": [],
            }
            await self.store.async_save(self.data)
            self._async_update_issues()

    async def async_snapshot(self) -> None:
        """Take a fresh, integrity-checked snapshot of the live database.

        With no snapshots kept, only check the live database.
        """
        await self.async_scan()
        async with self.lock:
            if self.incident and self.incident["status"] != SWAPPED:
                return
            started = dt_util.utcnow()
            if self.keep:
                ok = await self.hass.async_add_executor_job(
                    database.take_snapshot, self.db, self.snapshot_dir, self.keep
                )
            else:
                ok = await self.hass.async_add_executor_job(database.check_live, self.db)
            _LOGGER.info(
                "%s of %s %s in %s",
                "Snapshot" if self.keep else "Integrity check",
                self.db,
                "passed" if ok else "FAILED the integrity check",
                dt_util.utcnow() - started,
            )
            if ok:
                if self.keep:
                    taken = [started.isoformat(), *self.data["snapshots_taken"]]
                    self.data["snapshots_taken"] = taken[: self.keep]
                    await self.store.async_save(self.data)
                ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SNAPSHOT_CORRUPT)
            else:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_SNAPSHOT_CORRUPT,
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_SNAPSHOT_CORRUPT,
                    translation_placeholders={
                        "db": str(self.db),
                        "kept": _kept_sentence(self.data["snapshots_taken"]),
                    },
                )

    async def async_prepare(self) -> dict:
        """Build the rebuilt database (minutes on a Raspberry Pi)."""
        async with self.lock:
            incident = self.incident
            frozen = incident["frozen_snapshot"]
            summary = await self.hass.async_add_executor_job(
                database.prepare_recovery,
                self.db,
                incident["moved"],
                frozen and Path(frozen),
                self.work,
            )
            incident["summary"] = summary
            incident["status"] = PREPARED
            await self.store.async_save(self.data)
            return summary

    async def _async_on_close(self, _event: Event) -> None:
        """Swap the rebuilt database in once the recorder has closed the live one."""
        if not self.incident or self.incident["status"] != PREPARED:
            return
        recorder = get_instance(self.hass)
        # The recorder joins its thread at final write; wait here in case that timed out.
        await self.hass.async_add_executor_job(recorder.join, 20)
        if recorder.is_alive():
            _LOGGER.error("The recorder is still running; not swapping the rebuilt database in")
            return
        stamp = dt_util.utcnow().strftime("%Y%m%dT%H%M%S")
        target = self.work / "result.db"
        counts = await self.hass.async_add_executor_job(database.merge_live, target, self.db)
        aside = await self.hass.async_add_executor_job(
            database.swap_in, target, self.db, stamp
        )
        _LOGGER.warning("Swapped the rebuilt database in, merged %s since the corruption", counts)
        self.incident["status"] = SWAPPED
        self.incident["merged"] = counts
        self.incident["aside"] = [str(p) for p in aside]
        await self.store.async_save(self.data)

    async def async_discard(self) -> None:
        """Do not recover: forget the incident and resume snapshots."""
        async with self.lock:
            incident = self.incident
            self.data["ignored"].append(incident["moved"])
            await self.hass.async_add_executor_job(self._remove_files, incident, False)
            self.data["incident"] = None
            await self.store.async_save(self.data)
            self._async_update_issues()

    async def async_cleanup(self) -> None:
        """The user checked the history: delete the kept snapshot and the leftovers."""
        async with self.lock:
            incident = self.incident
            self.data["ignored"].append(incident["moved"])
            await self.hass.async_add_executor_job(self._remove_files, incident, True)
            self.data["incident"] = None
            await self.store.async_save(self.data)
            self._async_update_issues()

    def _remove_files(self, incident: dict, with_corrupt: bool) -> None:
        shutil.rmtree(self.work, ignore_errors=True)
        paths = [Path(p) for p in incident["aside"]]
        if incident["frozen_snapshot"]:
            _LOGGER.info("Deleting %s", incident["frozen_snapshot"])
            database.remove_db(Path(incident["frozen_snapshot"]))
        if with_corrupt:
            paths += database.find_corrupt_databases(self.db).get(incident["moved"], [])
        for path in paths:
            _LOGGER.info("Deleting %s", path)
            path.unlink(missing_ok=True)

    @callback
    def _async_update_issues(self) -> None:
        incident = self.incident
        status = incident and incident["status"]
        if status in (DETECTED, PREPARED):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_RECOVER,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_RECOVER,
                translation_placeholders={
                    "moved": local_time(incident["moved"]),
                    "snapshot": incident["frozen_snapshot"] or "none",
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_RECOVER)
        if status == SWAPPED:
            summary = incident["summary"]
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_CLEANUP,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_CLEANUP,
                translation_placeholders={
                    "moved": local_time(incident["moved"]),
                    "first": str(summary["first_state"]),
                    "snapshot": incident["frozen_snapshot"] or "none",
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_CLEANUP)

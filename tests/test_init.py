"""End to end: snapshot, corruption handled by the real recorder, repair flow, swap at shutdown."""

from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
import sqlite3

import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.recorder_recovery import database
from custom_components.recorder_recovery.const import (
    CONF_SNAPSHOT_DIR,
    CONF_SNAPSHOT_TIME,
    CONF_SNAPSHOTS_KEPT,
    DETECTED,
    DOMAIN,
    ISSUE_CLEANUP,
    ISSUE_RECOVER,
    SWAPPED,
)
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.components.recorder.util import dburl_to_path
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .test_database import clobber_index


@dataclass(slots=True)
class CorruptionTask(RecorderTask):
    """Run the recorder's own corruption handling, as after a malformed-database error."""

    commit_before = False

    def run(self, instance: Recorder) -> None:
        instance._handle_sqlite_corruption(True)


async def setup_entry(hass: HomeAssistant, tmp_path: Path, kept: int = 1) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SNAPSHOT_DIR: str(tmp_path / "snap"),
            CONF_SNAPSHOT_TIME: "04:30:00",
            CONF_SNAPSHOTS_KEPT: kept,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def record(hass: HomeAssistant, value: str) -> None:
    hass.states.async_set("sensor.energy", value)
    await async_wait_recording_done(hass)


def recorded(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT s.state FROM states s JOIN states_meta m USING (metadata_id) "
        "WHERE m.entity_id = 'sensor.energy' ORDER BY s.last_updated_ts"
    ).fetchall()
    con.close()
    return [r[0] for r in rows]


@pytest.mark.parametrize("kept", [1, 0])
async def test_recovery_end_to_end(
    recorder_mock: Recorder, hass: HomeAssistant, hass_client, tmp_path: Path, kept: int
) -> None:
    """With a snapshot, and with snapshots turned off (the corrupt database alone)."""
    db = Path(dburl_to_path(recorder_mock.db_url))
    assert await async_setup_component(hass, "repairs", {})
    restart = async_mock_service(hass, "homeassistant", "restart")
    entry = await setup_entry(hass, tmp_path, kept)
    manager = entry.runtime_data

    await record(hass, "1")
    await manager.async_snapshot()
    assert (tmp_path / "snap" / "snapshot.db").exists() == bool(kept)
    await record(hass, "2")  # only in the database that will get corrupt

    recorder_mock.queue_task(CorruptionTask())
    await async_wait_recording_done(hass)
    (moved,) = database.find_corrupt_databases(db)
    clobber_index(database.corrupt_main(db, moved), "ix_states_last_updated_ts")
    await record(hass, "3")  # only in the fresh database
    assert recorded(db) == ["3"]

    await manager.async_scan()
    assert manager.incident["status"] == DETECTED
    assert bool(manager.incident["frozen_snapshot"]) == bool(kept)
    assert not (tmp_path / "snap" / "snapshot.db").exists()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RECOVER)

    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": ISSUE_RECOVER}
    )
    assert resp.status == HTTPStatus.OK
    flow = await resp.json()
    assert flow["type"] == "menu"
    url = f"/api/repairs/issues/fix/{flow['flow_id']}"
    flow = await (await client.post(url, json={"next_step_id": "confirm"})).json()
    assert flow["step_id"] == "confirm"
    assert ("alone" in flow["description_placeholders"]["plan"]) == (not kept)
    flow = await (await client.post(url, json={})).json()
    assert flow["type"] == "progress"
    await hass.async_block_till_done()
    flow = await (await client.get(url)).json()
    assert flow["step_id"] == "restart", flow
    assert flow["description_placeholders"]["states"] == "2"
    flow = await (await client.post(url, json={})).json()
    assert flow["type"] == "create_entry"
    await hass.async_block_till_done()
    assert len(restart) == 1

    await hass.async_stop()

    assert manager.incident["status"] == SWAPPED
    assert recorded(db) == ["1", "2", "3"]
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert con.execute('SELECT count(*) FROM recorder_runs WHERE "end" IS NULL').fetchone()[0] == 0
    con.close()
    assert all(Path(p).exists() for p in manager.incident["aside"])
    if kept:
        # The kept snapshot stays a single file (no WAL/SHM next to it).
        assert [p.name for p in (tmp_path / "snap").iterdir()] == [
            Path(manager.incident["frozen_snapshot"]).name
        ]
    else:
        assert not (tmp_path / "snap").exists()


async def test_cleanup_after_swap(
    recorder_mock: Recorder, hass: HomeAssistant, hass_client, hass_storage, tmp_path: Path
) -> None:
    db = Path(dburl_to_path(recorder_mock.db_url))
    moved = "2026-12-02T03:12:51.123456+00:00"
    frozen = tmp_path / "snap" / "snapshot-before.db"
    frozen.parent.mkdir()
    keep = [frozen, Path(f"{db}.before-recovery.x"), database.corrupt_main(db, moved)]
    for path in keep:
        path.touch()
    hass_storage[DOMAIN] = {
        "version": 1,
        "key": DOMAIN,
        "data": {
            "snapshots_taken": [],
            "ignored": [],
            "incident": {
                "moved": moved,
                "frozen_snapshot": str(frozen),
                "status": SWAPPED,
                "summary": {"first_state": "2026-11-20T00:00:00"},
                "aside": [str(keep[1])],
            },
        },
    }
    assert await async_setup_component(hass, "repairs", {})
    entry = await setup_entry(hass, tmp_path)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CLEANUP)
    assert not ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RECOVER)

    client = await hass_client()
    flow = await (
        await client.post(
            "/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": ISSUE_CLEANUP}
        )
    ).json()
    assert flow["step_id"] == "confirm"
    flow = await (await client.post(f"/api/repairs/issues/fix/{flow['flow_id']}", json={})).json()
    assert flow["type"] == "create_entry"

    assert not any(p.exists() for p in keep)
    assert entry.runtime_data.incident is None
    assert not ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CLEANUP)


async def test_zero_snapshots_removes_the_rotation(
    recorder_mock: Recorder, hass: HomeAssistant, tmp_path: Path
) -> None:
    """Lowering the option to 0 deletes the rotating snapshots, not one kept for a recovery."""
    snap = tmp_path / "snap"
    snap.mkdir()
    for name in ("snapshot.db", "snapshot.1.db", "snapshot-before-20261202T031351Z.db"):
        (snap / name).touch()

    await setup_entry(hass, tmp_path, kept=0)

    assert [p.name for p in snap.iterdir()] == ["snapshot-before-20261202T031351Z.db"]

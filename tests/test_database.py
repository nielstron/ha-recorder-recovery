"""The database functions on their own: detection and the snapshot integrity gate."""

from pathlib import Path
import sqlite3

from custom_components.recorder_recovery import database


def make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("create table t(id integer primary key, v text)")
    con.execute("create index ix_t_v on t(v)")
    con.executemany("insert into t(v) values (?)", ((f"value {i} " * 8,) for i in range(3000)))
    con.commit()
    con.close()


def clobber_index(path: Path, index: str) -> None:
    """Overwrite an index's root page with foreign bytes, like the SD-card corruption."""
    con = sqlite3.connect(path)
    page_size = con.execute("pragma page_size").fetchone()[0]
    (root,) = con.execute("select rootpage from sqlite_master where name = ?", (index,)).fetchone()
    con.close()
    with path.open("r+b") as f:
        f.seek((root - 1) * page_size)
        f.write(b"\xff" * page_size)


def test_find_corrupt_databases(tmp_path: Path) -> None:
    db = tmp_path / "home-assistant_v2.db"
    t1, t2 = "2026-12-02T03:12:51.123456+00:00", "2026-12-03T03:12:51+00:00"
    for name in (
        f"home-assistant_v2.db.corrupt.{t1}",
        f"home-assistant_v2.db-wal.corrupt.{t1}",
        f"home-assistant_v2.db-wal.corrupt.{t2}",  # no main file: not a recoverable set
        "home-assistant_v2.db.corrupt.yesterday",
        "home-assistant_v2.db",
    ):
        (tmp_path / name).touch()

    found = database.find_corrupt_databases(db)

    assert list(found) == [t1]
    assert [p.name for p in found[t1]] == [
        f"home-assistant_v2.db-wal.corrupt.{t1}",
        f"home-assistant_v2.db.corrupt.{t1}",
    ]


def test_corrupt_live_db_never_replaces_the_snapshot(tmp_path: Path) -> None:
    db, snapshot = tmp_path / "live.db", tmp_path / "snap" / "snapshot.db"
    make_db(db)
    assert database.take_snapshot(db, snapshot.parent, 1)
    good = snapshot.read_bytes()

    clobber_index(db, "ix_t_v")

    assert not database.take_snapshot(db, snapshot.parent, 1)
    assert snapshot.read_bytes() == good
    assert list(snapshot.parent.iterdir()) == [snapshot]


def test_check_live_reads_only(tmp_path: Path) -> None:
    """With no snapshot kept, the live database is checked in place without writing."""
    (tmp_path / "db").mkdir()
    db = tmp_path / "db" / "live.db"
    make_db(db)
    before = db.read_bytes()
    assert database.check_live(db)
    clobber_index(db, "ix_t_v")
    after_clobber = db.read_bytes()
    assert not database.check_live(db)
    assert db.read_bytes() == after_clobber != before
    assert [p.name for p in db.parent.iterdir()] == ["live.db"]


def test_snapshots_rotate_by_rename(tmp_path: Path) -> None:
    """keep=3 holds the three newest snapshots; lowering keep drops the oldest."""
    db, snap = tmp_path / "live.db", tmp_path / "snap"
    make_db(db)
    for value in range(4):
        con = sqlite3.connect(db)
        con.execute("insert into t(v) values (?)", (f"generation {value}",))
        con.commit()
        con.close()
        assert database.take_snapshot(db, snap, 3)

    def newest(path: Path) -> str:
        con = sqlite3.connect(path)
        try:
            return con.execute("select v from t order by id desc limit 1").fetchone()[0]
        finally:
            con.close()

    assert sorted(p.name for p in snap.iterdir()) == ["snapshot.1.db", "snapshot.2.db", "snapshot.db"]
    assert [newest(database.snapshot_path(snap, i)) for i in range(3)] == [
        "generation 3",
        "generation 2",
        "generation 1",
    ]
    assert database.take_snapshot(db, snap, 1)
    assert [p.name for p in snap.iterdir()] == ["snapshot.db"]


MOVED = "2026-12-02T03:12:51+00:00"
T_SNAPSHOT = 1764600000.0  # 2025-12-01, before MOVED
T_MOVED = database.moved_at(MOVED).timestamp()


def make_recorder_db(path: Path) -> None:
    """The recorder tables prepare_recovery reads, with 100 states before the snapshot."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        create table schema_changes(change_id integer primary key, schema_version integer);
        insert into schema_changes(schema_version) values (50);
        create table recorder_runs(run_id integer primary key, start datetime, "end" datetime,
                                   closed_incorrect boolean);
        insert into recorder_runs(start) values ('2025-12-01 00:00:00');
        create table states_meta(metadata_id integer primary key, entity_id text unique);
        insert into states_meta(entity_id) values ('sensor.radar_parameter_34'), ('sensor.b');
        create table statistics(id integer primary key, start_ts float);
        create table states(state_id integer primary key, metadata_id integer, state text,
                            last_updated_ts float, last_reported_ts float, old_state_id integer);
        """
    )
    con.executemany(
        "insert into states values (?, 1, ?, ?, null, ?)",
        ((i, f"{i}", T_SNAPSHOT - 1000 + i, i - 1 or None) for i in range(1, 101)),
    )
    con.commit()
    con.close()


def test_recovery_builds_on_the_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "home-assistant_v2.db"
    snapshot = tmp_path / "snapshot.db"
    make_recorder_db(db)
    assert database.take_snapshot(db, snapshot.parent, 1)

    con = sqlite3.connect(db)
    # After the snapshot: 50 new states and an in-place last_reported update.
    con.executemany(
        "insert into states values (?, 1, ?, ?, null, ?)",
        ((i, f"{i}", T_SNAPSHOT + i, i - 1) for i in range(101, 151)),
    )
    con.execute("update states set last_reported_ts = ? where state_id = 50", (T_SNAPSHOT + 500,))
    con.execute("""update recorder_runs set "end" = '2025-12-01 12:00:00', closed_incorrect = 0""")
    # An entity renamed after the snapshot, and the purge clearing a link to a purged state.
    con.execute("update states_meta set entity_id = 'sensor.motion_range' where metadata_id = 1")
    con.execute("update states set old_state_id = null where state_id = 2")
    # What the corruption does to the old rows: a lost row, a garbled row, a phantom row,
    # and a garbled timestamp after the move.
    con.execute("delete from states where state_id = 20")
    con.execute("update states set state = 'garbage' where state_id = 10")
    con.execute("insert into states values (-5, 7, 'phantom', 0, null, null)")
    con.execute("update states set last_reported_ts = ? where state_id = 60", (T_MOVED + 99,))
    con.commit()
    con.close()
    db.rename(database.corrupt_main(db, MOVED))

    summary = database.prepare_recovery(db, MOVED, snapshot, tmp_path / "work")

    con = sqlite3.connect(tmp_path / "work" / "result.db")
    rows = {r[0]: r[1:] for r in con.execute("select state_id, state, last_reported_ts from states")}
    run = con.execute('select "end", closed_incorrect from recorder_runs').fetchone()
    names = [r[0] for r in con.execute("select entity_id from states_meta order by metadata_id")]
    old_state = con.execute("select old_state_id from states where state_id = 2").fetchone()[0]
    con.close()
    assert run == ("2025-12-01 12:00:00", 0)
    assert names == ["sensor.motion_range", "sensor.b"]
    assert old_state == 1
    assert sorted(rows) == list(range(1, 151))
    assert rows[10] == ("10", None)
    assert rows[20] == ("20", None)
    assert rows[50] == ("50", T_SNAPSHOT + 500)
    assert rows[60] == ("60", None)
    assert rows[150] == ("150", None)
    assert summary["base"] == "snapshot"
    assert summary["since_snapshot"] == {"states": 50}
    assert summary["restored_from_snapshot"] == 1
    assert summary["differing"] == 2  # the garbled and the phantom row
    assert summary["updated_in_place"] == 3  # last_reported of state 50, end of the run, rename
    assert summary["states"] == 150

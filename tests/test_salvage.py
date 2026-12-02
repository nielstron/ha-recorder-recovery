"""The database functions on their own: detection and the snapshot integrity gate."""

from pathlib import Path
import sqlite3

from custom_components.recorder_salvage import salvage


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
        f"home-assistant_v2.db-wal.corrupt.{t2}",  # no main file: not a salvageable set
        "home-assistant_v2.db.corrupt.yesterday",
        "home-assistant_v2.db",
    ):
        (tmp_path / name).touch()

    found = salvage.find_corrupt_databases(db)

    assert list(found) == [t1]
    assert [p.name for p in found[t1]] == [
        f"home-assistant_v2.db-wal.corrupt.{t1}",
        f"home-assistant_v2.db.corrupt.{t1}",
    ]


def test_corrupt_live_db_never_replaces_the_snapshot(tmp_path: Path) -> None:
    db, snapshot = tmp_path / "live.db", tmp_path / "snap" / "snapshot.db"
    make_db(db)
    assert salvage.take_snapshot(db, snapshot)
    good = snapshot.read_bytes()

    clobber_index(db, "ix_t_v")

    assert not salvage.take_snapshot(db, snapshot)
    assert snapshot.read_bytes() == good
    assert list(snapshot.parent.iterdir()) == [snapshot]

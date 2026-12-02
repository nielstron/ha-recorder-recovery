"""Database work, all blocking: snapshots, detection, salvage and the final merge.

Everything that touches the live database uses Python's sqlite3 module, the same SQLite
library the recorder uses. sqlite_recover bundles its own SQLite and is only ever pointed
at the moved-away corrupt files: POSIX locks belong to the process, so a second SQLite
library closing a handle on the live file would drop the recorder's locks.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3

_LOGGER = logging.getLogger(__name__)

# The UTC isoformat() suffix that recorder.util.move_away_broken_database appends.
CORRUPT_TIME = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?\+00:00"
SQLITE_SUFFIXES = ("", "-wal", "-shm")


def find_corrupt_databases(db: Path) -> dict[str, list[Path]]:
    """Return the database sets the recorder moved away next to db, keyed by move time."""
    pattern = re.compile(rf"{re.escape(db.name)}(?:-wal|-shm)?\.corrupt\.({CORRUPT_TIME})")
    found: dict[str, list[Path]] = defaultdict(list)
    for path in db.parent.iterdir():
        if match := pattern.fullmatch(path.name):
            found[match[1]].append(path)
    return {
        moved: sorted(paths)
        for moved, paths in found.items()
        if corrupt_main(db, moved).exists()
    }


def corrupt_main(db: Path, moved: str) -> Path:
    """Path of the moved-away main database file."""
    return db.with_name(f"{db.name}.corrupt.{moved}")


def remove_db(path: Path) -> None:
    """Delete a database file with its WAL and shared-memory files."""
    for suffix in SQLITE_SUFFIXES:
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def moved_at(moved: str) -> datetime:
    """Parse the time suffix of a moved-away database."""
    return datetime.fromisoformat(moved)


def intact(con: sqlite3.Connection, schema: str = "main") -> bool:
    """Run a full integrity check; a malformed file raises instead of returning rows."""
    try:
        return con.execute(f"PRAGMA {schema}.integrity_check").fetchall() == [("ok",)]
    except sqlite3.DatabaseError:
        return False


def take_snapshot(db: Path, target: Path) -> bool:
    """Copy the live database to target with SQLite's online backup API.

    The copy is a consistent read transaction while the recorder keeps writing. It only
    replaces the previous snapshot if it passes an integrity check, so a database that is
    already silently corrupt never overwrites the last good snapshot. Returns whether the
    copy was intact.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        src.close()
    # The copy inherits WAL mode; a plain journal keeps it a single file.
    dst.execute("PRAGMA journal_mode=DELETE")
    ok = intact(dst)
    dst.close()
    if ok:
        os.replace(tmp, target)
    else:
        tmp.unlink()
    return ok


def _schema_version(con: sqlite3.Connection, schema: str) -> int:
    return con.execute(f"SELECT max(schema_version) FROM {schema}.schema_changes").fetchone()[0]


def prepare_salvage(db: Path, moved: str, snapshot: Path | None, work: Path) -> dict:
    """Build work/salvage.db from the moved-away corrupt database and the snapshot.

    The corrupt database goes through SQLite's recover extension. Its result is the base,
    as it is newer than the snapshot; rows that the corruption destroyed are filled in
    from the snapshot. Returns a summary for the user.
    """
    from sqlite_recover import recover  # noqa: PLC0415  (heavy, only needed here)

    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    salvage = work / "salvage.db"
    summary: dict = {"from_corrupt": False, "from_snapshot": {}}

    main = corrupt_main(db, moved)
    if main.exists():
        wal = db.with_name(f"{db.name}-wal.corrupt.{moved}")
        if wal.exists() and wal.stat().st_size:
            # The WAL must sit next to the database under the matching name to be applied.
            src = work / "corrupt.db"
            shutil.copyfile(main, src)
            shutil.copyfile(wal, work / "corrupt.db-wal")
            src_uri = str(src)
        else:
            src_uri = f"{main.as_uri()}?immutable=1"
        recover(src_uri, salvage)
        for suffix in SQLITE_SUFFIXES:
            (work / f"corrupt.db{suffix}").unlink(missing_ok=True)
        summary["from_corrupt"] = True
    elif snapshot is not None:
        shutil.copyfile(snapshot, salvage)
        snapshot = None
    else:
        raise FileNotFoundError("Neither the corrupt database nor a snapshot is left")

    con = sqlite3.connect(salvage, isolation_level=None, uri=True)  # uri: for ATTACH
    try:
        summary["lost_and_found"] = 0
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'lost_and_found'"
        ).fetchone():
            summary["lost_and_found"] = con.execute(
                "SELECT count(*) FROM lost_and_found"
            ).fetchone()[0]
            con.execute("DROP TABLE lost_and_found")
        if snapshot is not None:
            summary["from_snapshot"] = _fill_from(con, snapshot)
        if not intact(con):
            raise RuntimeError("The salvaged database failed the integrity check")
        summary["states"], first, last = con.execute(
            "SELECT count(*), min(last_updated_ts), max(last_updated_ts) FROM states"
        ).fetchone()
        summary["first_state"] = first and datetime.fromtimestamp(first).isoformat()
        summary["last_state"] = last and datetime.fromtimestamp(last).isoformat()
        summary["statistics"] = con.execute("SELECT count(*) FROM statistics").fetchone()[0]
    finally:
        con.close()
    return summary


def _fill_from(con: sqlite3.Connection, snapshot: Path) -> dict[str, int]:
    """Insert the snapshot rows that are missing in the salvage database.

    Both files descend from the same database, so equal primary keys are the same row.
    """
    con.execute("ATTACH DATABASE ? AS s", (f"{snapshot.as_uri()}?mode=ro",))
    try:
        if _schema_version(con, "s") != _schema_version(con, "main"):
            _LOGGER.warning("Snapshot has another schema version; not using it")
            return {}
        added = {}
        con.execute("BEGIN")
        tables = con.execute(
            "SELECT name FROM main.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (table,) in tables:
            snap_cols = {r[1] for r in con.execute(f'PRAGMA s.table_info("{table}")')}
            cols = ", ".join(
                f'"{r[1]}"'
                for r in con.execute(f'PRAGMA main.table_info("{table}")')
                if r[1] in snap_cols
            )
            if not cols:
                continue
            cur = con.execute(
                f'INSERT OR IGNORE INTO main."{table}" ({cols}) SELECT {cols} FROM s."{table}"'
            )
            if cur.rowcount:
                added[table] = cur.rowcount
        con.execute("COMMIT")
        return added
    finally:
        con.execute("DETACH DATABASE s")


def merge_live(target: Path, live: Path) -> dict[str, int]:
    """Merge the states and events the recorder wrote since the move into target.

    Statistics are not copied: the fresh database restarted the sums of total and
    total_increasing sensors at 0. The recorder compiles the missing statistics from the
    merged states after it starts, beginning after max(statistics_runs.start).
    """
    con = sqlite3.connect(target, isolation_level=None, uri=True)  # uri: for ATTACH
    con.execute("ATTACH DATABASE ? AS l", (f"{live.as_uri()}?mode=ro",))
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]  # noqa: E731
    counts = {}
    con.execute("BEGIN")

    # states_meta: entity_id -> metadata_id
    con.execute(
        "INSERT INTO main.states_meta(entity_id) SELECT entity_id FROM l.states_meta "
        "WHERE entity_id NOT IN (SELECT entity_id FROM main.states_meta)"
    )
    con.execute(
        "CREATE TEMP TABLE map_meta AS SELECT lm.metadata_id AS lid, mm.metadata_id AS mid "
        "FROM l.states_meta lm JOIN main.states_meta mm USING (entity_id)"
    )

    # state_attributes: deduplicate on (hash, shared_attrs)
    con.execute("CREATE TEMP TABLE map_attr(lid INTEGER PRIMARY KEY, mid INTEGER)")
    con.execute(
        "INSERT INTO map_attr SELECT la.attributes_id, "
        "(SELECT ma.attributes_id FROM main.state_attributes ma WHERE ma.hash = la.hash "
        " AND ma.shared_attrs = la.shared_attrs ORDER BY ma.attributes_id LIMIT 1) "
        "FROM l.state_attributes la"
    )
    for (lid,) in con.execute("SELECT lid FROM map_attr WHERE mid IS NULL").fetchall():
        cur = con.execute(
            "INSERT INTO main.state_attributes(hash, shared_attrs) "
            "SELECT hash, shared_attrs FROM l.state_attributes WHERE attributes_id = ?",
            (lid,),
        )
        con.execute("UPDATE map_attr SET mid = ? WHERE lid = ?", (cur.lastrowid, lid))

    # states: new ids above the old ones; skip states already in target
    con.execute(
        "CREATE TEMP TABLE new_states AS SELECT s.* FROM l.states s "
        "JOIN map_meta mm ON mm.lid = s.metadata_id "
        "WHERE NOT EXISTS (SELECT 1 FROM main.states t WHERE t.metadata_id = mm.mid "
        "                  AND t.last_updated_ts = s.last_updated_ts) ORDER BY s.state_id"
    )
    offset = one("SELECT coalesce(max(state_id), 0) FROM main.states")
    cols = [r[1] for r in con.execute("PRAGMA l.table_info(states)")]
    sel = []
    for c in cols:
        if c == "state_id":
            sel.append(f"s.state_id + {offset}")
        elif c == "metadata_id":
            sel.append("(SELECT mid FROM map_meta WHERE lid = s.metadata_id)")
        elif c == "attributes_id":
            sel.append("(SELECT mid FROM map_attr WHERE lid = s.attributes_id)")
        elif c == "old_state_id":
            # inside the live DB: shift; first live state of an entity: link to its last old state
            sel.append(
                "CASE WHEN s.old_state_id IN (SELECT state_id FROM new_states) "
                f"THEN s.old_state_id + {offset} "
                "ELSE (SELECT max(t.state_id) FROM main.states t "
                "      WHERE t.metadata_id = (SELECT mid FROM map_meta WHERE lid = s.metadata_id) "
                f"       AND t.state_id <= {offset}) END"
            )
        else:
            sel.append(f"s.{c}")
    counts["states"] = con.execute(
        f"INSERT INTO main.states({', '.join(cols)}) SELECT {', '.join(sel)} FROM new_states s"
    ).rowcount

    # event_types, event_data, events
    con.execute(
        "INSERT INTO main.event_types(event_type) SELECT event_type FROM l.event_types "
        "WHERE event_type NOT IN (SELECT event_type FROM main.event_types)"
    )
    con.execute(
        "CREATE TEMP TABLE map_etype AS SELECT le.event_type_id AS lid, me.event_type_id AS mid "
        "FROM l.event_types le JOIN main.event_types me USING (event_type)"
    )
    con.execute("CREATE TEMP TABLE map_data(lid INTEGER PRIMARY KEY, mid INTEGER)")
    con.execute(
        "INSERT INTO map_data SELECT ld.data_id, "
        "(SELECT md.data_id FROM main.event_data md WHERE md.hash = ld.hash "
        " AND md.shared_data = ld.shared_data ORDER BY md.data_id LIMIT 1) FROM l.event_data ld"
    )
    for (lid,) in con.execute("SELECT lid FROM map_data WHERE mid IS NULL").fetchall():
        cur = con.execute(
            "INSERT INTO main.event_data(hash, shared_data) "
            "SELECT hash, shared_data FROM l.event_data WHERE data_id = ?",
            (lid,),
        )
        con.execute("UPDATE map_data SET mid = ? WHERE lid = ?", (cur.lastrowid, lid))
    ecols = [r[1] for r in con.execute("PRAGMA l.table_info(events)") if r[1] != "event_id"]
    esel = [
        "(SELECT mid FROM map_etype WHERE lid = e.event_type_id)"
        if c == "event_type_id"
        else "(SELECT mid FROM map_data WHERE lid = e.data_id)"
        if c == "data_id"
        else f"e.{c}"
        for c in ecols
    ]
    counts["events"] = con.execute(
        f"INSERT INTO main.events({', '.join(ecols)}) SELECT {', '.join(esel)} FROM l.events e "
        "WHERE NOT EXISTS (SELECT 1 FROM main.events t WHERE t.time_fired_ts = e.time_fired_ts "
        "                  AND t.context_id_bin IS e.context_id_bin) ORDER BY e.event_id"
    ).rowcount

    # recorder_runs: close the run that was open when the database was moved away
    con.execute(
        'UPDATE main.recorder_runs SET "end" = (SELECT min(start) FROM l.recorder_runs), '
        'closed_incorrect = 1 WHERE "end" IS NULL'
    )
    con.execute(
        'INSERT INTO main.recorder_runs(start, "end", closed_incorrect, created) '
        'SELECT start, "end", closed_incorrect, created FROM l.recorder_runs ORDER BY run_id'
    )
    con.execute("COMMIT")
    con.execute("DETACH DATABASE l")
    con.close()
    return counts


def swap_in(salvage: Path, db: Path, stamp: str) -> list[Path]:
    """Move the live database aside and put the salvaged one in its place.

    Call only while the recorder has the database closed. Returns the moved-aside files.
    """
    aside = []
    for suffix in SQLITE_SUFFIXES:
        path = Path(f"{db}{suffix}")
        if path.exists():
            dest = Path(f"{db}{suffix}.before-salvage.{stamp}")
            path.rename(dest)
            aside.append(dest)
    os.replace(salvage, db)
    return aside

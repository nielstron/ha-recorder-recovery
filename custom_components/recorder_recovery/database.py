"""Database work, all blocking: snapshots, detection, recovery and the final merge.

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


def check_live(db: Path) -> bool:
    """Run a full integrity check on the live database through a read-only connection.

    For when no snapshot is kept: nothing is written. In WAL mode it is a read transaction
    like any other, so the recorder keeps writing meanwhile.
    """
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    try:
        return intact(con)
    finally:
        con.close()


def remove_snapshots(directory: Path) -> None:
    """Delete the rotating snapshots (not a snapshot kept for a recovery)."""
    for path in [directory / "snapshot.db", *directory.glob("snapshot.*.db")]:
        if path.name == "snapshot.db" or path.name.split(".")[1].isdigit():
            path.unlink(missing_ok=True)


def snapshot_path(directory: Path, index: int) -> Path:
    """The newest snapshot is snapshot.db, older ones snapshot.1.db, snapshot.2.db, ..."""
    return directory / ("snapshot.db" if index == 0 else f"snapshot.{index}.db")


def take_snapshot(db: Path, directory: Path, keep: int) -> bool:
    """Copy the live database into directory with SQLite's online backup API.

    The copy is a consistent read transaction while the recorder keeps writing. It only
    becomes the newest snapshot if it passes an integrity check, so a database that is
    already silently corrupt never pushes out a good snapshot. The older snapshots move one
    place down by renaming, up to keep in all. Returns whether the copy was intact.
    """
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / "snapshot.db.tmp"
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
    if not ok:
        tmp.unlink()
        return False
    for path in directory.glob("snapshot.*.db"):
        if (index := path.name.split(".")[1]).isdigit() and int(index) >= keep:
            path.unlink()
    for index in range(keep - 1, 0, -1):
        if (older := snapshot_path(directory, index - 1)).exists():
            older.rename(snapshot_path(directory, index))
    os.replace(tmp, snapshot_path(directory, 0))
    return True


def _schema_version(con: sqlite3.Connection, schema: str) -> int:
    return con.execute(f"SELECT max(schema_version) FROM {schema}.schema_changes").fetchone()[0]


def prepare_recovery(db: Path, moved: str, snapshot: Path | None, work: Path) -> dict:
    """Build work/result.db from the snapshot and the moved-away corrupt database.

    The snapshot passed an integrity check, so every row up to it comes from the snapshot.
    The corrupt database goes through SQLite's recover extension and adds the rows written
    between the snapshot and the corruption. Without a usable snapshot the recovered
    database is used alone. Returns a summary for the user.
    """
    from sqlite_recover import recover  # noqa: PLC0415  (heavy, only needed here)

    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    result = work / "result.db"
    recovered = work / "recovered.db"
    summary: dict = {"base": None, "lost_and_found": 0}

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
        recover(src_uri, recovered)
        for suffix in SQLITE_SUFFIXES:
            (work / f"corrupt.db{suffix}").unlink(missing_ok=True)
        con = sqlite3.connect(recovered, isolation_level=None)
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'lost_and_found'").fetchone():
            summary["lost_and_found"] = con.execute(
                "SELECT count(*) FROM lost_and_found"
            ).fetchone()[0]
            con.execute("DROP TABLE lost_and_found")
        version = _schema_version(con, "main")
        con.close()
        if snapshot is not None and _file_schema_version(snapshot) != version:
            _LOGGER.warning("Snapshot has another schema version; not using it")
            snapshot = None

    if snapshot is not None:
        shutil.copyfile(snapshot, result)
        summary["base"] = "snapshot"
        if recovered.exists():
            summary |= _add_since_snapshot(result, recovered, moved_at(moved).timestamp())
            recovered.unlink()
    elif recovered.exists():
        recovered.rename(result)
        summary["base"] = "recovered"
    else:
        raise FileNotFoundError("Neither the corrupt database nor a snapshot is left")

    con = sqlite3.connect(result, isolation_level=None)
    try:
        if not intact(con):
            raise RuntimeError("The rebuilt database failed the integrity check")
        summary["states"], first, last = con.execute(
            "SELECT count(*), min(last_updated_ts), max(last_updated_ts) FROM states"
        ).fetchone()
        summary["first_state"] = first and datetime.fromtimestamp(first).isoformat()
        summary["last_state"] = last and datetime.fromtimestamp(last).isoformat()
        summary["statistics"] = con.execute("SELECT count(*) FROM statistics").fetchone()[0]
    finally:
        con.close()
    return summary


def _file_schema_version(path: Path) -> int:
    con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return _schema_version(con, "main")
    finally:
        con.close()


# Columns the recorder changes in existing rows; see _add_since_snapshot. "*" is every
# column but the primary key.
IN_PLACE = {
    "states": ("last_reported_ts", "old_state_id"),
    "recorder_runs": ("end", "closed_incorrect"),
    "states_meta": ("entity_id",),
    "statistics_meta": "*",
}
# The renames among them, taken from the recovered database as they are.
RENAMES = ("states_meta", "statistics_meta")


def _in_place(con: sqlite3.Connection, table: str) -> tuple[str, ...]:
    cols = IN_PLACE.get(table, ())
    if cols == "*":
        cols = tuple(r[1] for r in con.execute(f'PRAGMA main.table_info("{table}")') if not r[5])
    return cols


def _add_since_snapshot(result: Path, recovered: Path, moved_ts: float) -> dict:
    """Add the recovered rows written after the snapshot to result, a copy of the snapshot.

    Both files descend from the same database and the recover extension keeps rowids. SQLite
    gives a new row max(rowid) + 1, so per table the rows above the snapshot's largest rowid
    are the ones written after the snapshot. Recovered rows at or below it are ignored: the
    snapshot has the verified version, and a recovered row it lacks was either purged or
    comes from a damaged page.

    The recorder also changes some existing rows (IN_PLACE); those changes are not counted
    as disagreeing. Taken from the recovered row: states.last_reported_ts when an entity
    reports an unchanged state (if newer than the snapshot's and not after the corruption),
    recorder_runs.end when a run ends, and the entity and statistic ids and metadata when an
    entity is renamed. Kept from the snapshot: states.old_state_id, which the purge clears
    when it deletes the old state; the snapshot still has that state.
    """
    con = sqlite3.connect(result, isolation_level=None, uri=True)  # uri: for ATTACH
    con.execute("ATTACH DATABASE ? AS r", (f"{recovered.as_uri()}?mode=ro",))
    since: dict[str, int] = {}
    restored = differing = 0
    con.execute("BEGIN")
    tables = [
        name
        for (name,) in con.execute(
            "SELECT name FROM main.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    snapshot_max = {}
    for table in tables:
        rec_cols = {r[1] for r in con.execute(f'PRAGMA r.table_info("{table}")')}
        if not rec_cols:
            continue
        cols = [r[1] for r in con.execute(f'PRAGMA main.table_info("{table}")') if r[1] in rec_cols]
        col_list = ", ".join(f'"{c}"' for c in cols)
        top = snapshot_max[table] = con.execute(
            f'SELECT coalesce(max(rowid), 0) FROM main."{table}"'
        ).fetchone()[0]
        # Before inserting: rows of the snapshot that the recover extension did not find,
        # and recovered rows up to the snapshot that are not in it as they are.
        restored += con.execute(
            f'SELECT count(*) FROM main."{table}" '
            f'WHERE rowid NOT IN (SELECT rowid FROM r."{table}" WHERE rowid <= ?)',
            (top,),
        ).fetchone()[0]
        in_place = _in_place(con, table)
        compared = ", ".join(f'"{c}"' for c in cols if c not in in_place)
        differing += con.execute(
            f'SELECT count(*) FROM (SELECT rowid, {compared} FROM r."{table}" WHERE rowid <= ? '
            f'EXCEPT SELECT rowid, {compared} FROM main."{table}")',
            (top,),
        ).fetchone()[0]
        cur = con.execute(
            f'INSERT OR IGNORE INTO main."{table}" ({col_list}) '
            f'SELECT {col_list} FROM r."{table}" WHERE rowid > ? ORDER BY rowid',
            (top,),
        )
        if cur.rowcount:
            since[table] = cur.rowcount
    updated = 0
    if "states" in snapshot_max:
        updated += con.execute(
            "UPDATE main.states AS s SET last_reported_ts = r.last_reported_ts "
            "FROM r.states AS r WHERE r.state_id = s.state_id AND s.state_id <= ? "
            "AND r.metadata_id IS s.metadata_id AND r.last_updated_ts IS s.last_updated_ts "
            "AND r.last_reported_ts > coalesce(s.last_reported_ts, s.last_updated_ts) "
            "AND r.last_reported_ts <= ?",
            (snapshot_max["states"], moved_ts),
        ).rowcount
    for table in RENAMES:
        if table not in snapshot_max:
            continue
        cols = _in_place(con, table)
        updated += con.execute(
            f'UPDATE OR IGNORE main."{table}" AS s SET '
            + ", ".join(f'"{c}" = r."{c}"' for c in cols)
            + f' FROM r."{table}" AS r WHERE r.rowid = s.rowid AND s.rowid <= ? AND ('
            + " OR ".join(f'r."{c}" IS NOT s."{c}"' for c in cols)
            + ")",
            (snapshot_max[table],),
        ).rowcount
    if "recorder_runs" in snapshot_max:
        updated += con.execute(
            'UPDATE main.recorder_runs AS s SET "end" = r."end", '
            "closed_incorrect = r.closed_incorrect FROM r.recorder_runs AS r "
            'WHERE r.run_id = s.run_id AND r.start = s.start AND s."end" IS NULL '
            'AND r."end" IS NOT NULL'
        ).rowcount
    snapshot_until = con.execute(
        "SELECT max(last_updated_ts) FROM main.states WHERE state_id <= ?",
        (snapshot_max.get("states", 0),),
    ).fetchone()[0]
    con.execute("COMMIT")
    con.execute("DETACH DATABASE r")
    con.close()
    return {
        "snapshot_until": snapshot_until and datetime.fromtimestamp(snapshot_until).isoformat(),
        "since_snapshot": since,
        "restored_from_snapshot": restored,
        "differing": differing,
        "updated_in_place": updated,
    }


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


def swap_in(result: Path, db: Path, stamp: str) -> list[Path]:
    """Move the live database aside and put the rebuilt one in its place.

    Call only while the recorder has the database closed. Returns the moved-aside files.
    """
    aside = []
    for suffix in SQLITE_SUFFIXES:
        path = Path(f"{db}{suffix}")
        if path.exists():
            dest = Path(f"{db}{suffix}.before-recovery.{stamp}")
            path.rename(dest)
            aside.append(dest)
    os.replace(result, db)
    return aside

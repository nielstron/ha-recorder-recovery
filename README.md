# Recorder Salvage

A Home Assistant integration that keeps your history and long-term statistics when the recorder's SQLite
database gets corrupt.

When the recorder finds its database malformed (usually during the nightly purge or at startup), it renames
the file to `home-assistant_v2.db.corrupt.<time>` and starts an empty database. Your history and energy
statistics are then gone from the UI, although most of the data is still in the moved file. Recorder Salvage
gets it back:

1. **Daily snapshot.** Once a day (default 04:30, after the nightly purge) it copies the live database with
   SQLite's online backup API and runs a full integrity check on the copy. Only an intact copy replaces the
   previous snapshot, so a database that is already silently corrupt never overwrites the last good snapshot.
   A failed check raises a repair issue right away, often before the recorder notices.
2. **Detection.** Every five minutes it looks for databases the recorder moved away. When it finds one, it
   keeps the snapshot from before the corruption (it is no longer overwritten) and raises a repair issue.
3. **Salvage.** The repair runs SQLite's recover extension (what `sqlite3 .recover` uses, through
   [sqlite-recover](https://github.com/nielstron/sqlite-recover)) on the moved file, fills rows the corruption
   destroyed from the snapshot, checks the result and asks to restart. While Home Assistant shuts down, after
   the recorder has closed the database, the states and events recorded since the corruption are merged in
   and the salvaged database replaces the current one. After the restart the recorder compiles the missing
   statistics by itself.
4. **Cleanup.** A second repair issue asks you to check the history. Once it looks right, it deletes the kept
   snapshot, the moved-away corrupt files and the replaced database. Until then everything stays on disk.

There is also a `recorder_salvage.take_snapshot` action, for example before an upgrade.

## Installation

HACS → ⋮ → Custom repositories → add `https://github.com/nielstron/ha-recorder-salvage` as an integration,
install **Recorder Salvage**, restart, then add it under Settings → Devices & services.

Only the default SQLite database is supported (not MariaDB or PostgreSQL).

## Disk space and wear

- The snapshot is as large as the database and is rewritten every day. On an SD card that is a full database
  write per day: if you can, choose a snapshot folder on another disk.
- The default folder `/config/.cache/recorder_salvage` is excluded from Home Assistant backups, which contain
  the database already.
- A salvage temporarily needs about twice the database size in `/config/.cache`.

## How the salvage merges data

| Data | Source |
|---|---|
| everything up to the corruption | the recovered corrupt database, completed from the snapshot (same primary keys) |
| states and events since the corruption | the fresh database, merged during shutdown with new ids |
| statistics since the corruption | recompiled by the recorder after the restart (the fresh database restarted the sums at 0) |

Rows SQLite cannot attribute to a table (its `lost_and_found`) are dropped.

## Safety notes

- The live database is only ever read through Python's `sqlite3` module, the same SQLite library the recorder
  uses. `sqlite-recover` bundles its own SQLite and only opens the moved-away files: POSIX locks belong to the
  process, so a second SQLite library closing a handle on the live file would silently drop the recorder's locks.
- Corruption without a crash or power loss often means failing storage. Snapshots and salvage do not fix that.

## Development

```bash
git clone https://github.com/nielstron/sqlite-recover ../sqlite-recover
uv run pytest
```

The tests run the real recorder on an on-disk database, corrupt it through the recorder's own corruption
handling, go through the repair flow over the HTTP API and check the database after shutdown.

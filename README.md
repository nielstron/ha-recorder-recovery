# Recorder Recovery

A Home Assistant integration that keeps your history and long-term statistics when the recorder's SQLite
database gets corrupt.

When the recorder finds its database malformed (usually during the nightly purge or at startup), it renames
the file to `home-assistant_v2.db.corrupt.<time>` and starts an empty database. Your history and energy
statistics are then gone from the UI, although most of the data is still in the moved file. Recorder Recovery
gets it back:

1. **Daily snapshot.** Once a day (default 04:30, after the nightly purge) it copies the live database with
   SQLite's online backup API and runs a full integrity check on the copy. Only an intact copy replaces the
   previous snapshot, so a database that is already silently corrupt never overwrites the last good snapshot.
   A failed check raises a repair issue right away, often before the recorder notices. By default one
   snapshot is kept; the options can keep more daily ones.
2. **Detection.** Every five minutes it looks for databases the recorder moved away. When it finds one, it
   keeps the snapshot from before the corruption (it is no longer overwritten) and raises a repair issue.
3. **Recovery.** The repair rebuilds the history from the snapshot and the moved file, which it reads with
   SQLite's recover extension (what `sqlite3 .recover` uses, through
   [sqlite-recover](https://github.com/nielstron/sqlite-recover)), checks the result and asks to restart.
   While Home Assistant shuts down, after the recorder has closed the database, the states and events
   recorded since the corruption are merged in and the rebuilt database replaces the current one. After the restart the recorder compiles the missing
   statistics by itself.
4. **Cleanup.** A second repair issue asks you to check the history. Once it looks right, it deletes the kept
   snapshot, the moved-away corrupt files and the replaced database. Until then everything stays on disk.

There is also a `recorder_recovery.take_snapshot` action, for example before an upgrade.

## What it looks like

After the recorder moved its corrupt database away, the history only goes back to the move:

<img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/history-cut.png" alt="History of a temperature sensor that starts at the corruption" width="652">

Recorder Recovery raises a repair issue:

<img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/repairs-list.png" alt="The repair issue in Settings → Repairs" width="600">

<img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/recover-1-menu.png" alt="The repair dialog: recover or not" width="400"> <img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/recover-2-confirm.png" alt="What the recovery does" width="400"> <img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/recover-3-ready.png" alt="Summary before the restart" width="400">

After the restart the history is complete again, and a second issue offers to delete the old copies:

<img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/history-recovered.png" alt="The same history after the recovery, without a gap" width="652">

<img src="https://raw.githubusercontent.com/nielstron/ha-recorder-recovery/main/docs/cleanup.png" alt="The cleanup dialog" width="400">

(Screenshots from a test instance with a simulated corruption.)

## Installation

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=nielstron&repository=ha-recorder-recovery&category=integration)

Or in HACS → ⋮ → Custom repositories, add `https://github.com/nielstron/ha-recorder-recovery` as an
integration. Install **Recorder Recovery**, restart Home Assistant, then add the integration:

[![Open your Home Assistant instance and start setting up Recorder Recovery.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=recorder_recovery)

Only the default SQLite database is supported (not MariaDB or PostgreSQL).

## Disk space and wear

- A snapshot is as large as the database, and the newest one is rewritten every day. On an SD card that is a
  full database write per day: if you can, choose a snapshot folder on another disk or a network share.
  Keeping more snapshots costs disk space but no extra writes, as older ones are renamed, not copied.
- The default folder `/config/.cache/recorder_recovery` is excluded from Home Assistant backups, which contain
  the database already.
- A recovery temporarily needs about twice the database size in `/config/.cache`.

## How the recovery merges data

| Data | Source |
|---|---|
| everything up to the last snapshot | the snapshot, which passed SQLite's integrity check |
| from the snapshot to the corruption | rows recovered from the corrupt database |
| states and events since the corruption | the fresh database, merged during shutdown with new ids |
| statistics since the corruption | recompiled by the recorder after the restart (the fresh database restarted the sums at 0) |

All three databases descend from one another, and SQLite numbers new rows above the largest existing id.
So per table, the recovered rows above the snapshot's largest id are the ones written after the snapshot.
Recovered rows at or below it are ignored, as the snapshot has the verified version; the summary counts
how many of them disagreed with it. Changes the recorder makes to existing rows are taken from the recovered
database: `last_reported` when an entity reports an unchanged state, the end of a recorder run, and entity
and statistic renames. Without a usable
snapshot, everything up to the corruption comes from the recovered database. Rows SQLite cannot
attribute to a table (its `lost_and_found`) are dropped.

## Safety notes

- The live database is only ever read through Python's `sqlite3` module, the same SQLite library the recorder
  uses. `sqlite-recover` bundles its own SQLite and only opens the moved-away files: POSIX locks belong to the
  process, so a second SQLite library closing a handle on the live file would silently drop the recorder's locks.
- Corruption without a crash or power loss often means failing storage. Snapshots and recovery do not fix that.

## Development

```bash
uv run pytest
```

The tests run the real recorder on an on-disk database, corrupt it through the recorder's own corruption
handling, go through the repair flow over the HTTP API and check the database after shutdown.

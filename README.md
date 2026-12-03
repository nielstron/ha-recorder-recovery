# Recorder Recovery

The Home Assistant recovery can corrupt due to SD Card failures or other write issues. The HA default in that case is to discard the entire history of your sensors, even when much data can be recovered.
This custom integration allows you to attempt a recovery after a failure was detected.

It ensures validity of your database through three steps: 1) Keep daily backups and check them for validity, 2) Allow attempting recovery of the DB from the UI, 3) Cleaning up outdated backups and recovery files if everything looks good.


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

## Detailed behavior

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

## How the recovery merges data

| Data | Source |
|---|---|
| everything up to the last snapshot | the snapshot, which passed SQLite's integrity check |
| from the snapshot to the corruption | rows recovered from the corrupt database |
| states and events since the corruption | the fresh database, merged during shutdown with new ids |
| statistics since the corruption | recompiled by the recorder after the restart (the fresh database restarted the sums at 0) |

## Disk space and wear

- Each snapshot is the size of the original database. The latest one is rewritten every day. If you can, choose a snapshot folder on another disk or a network share.
  Keeping more snapshots costs disk space but no extra writes, as older ones are renamed, not copied.
- A recovery temporarily needs about twice the database size in `/config/.cache`.

> Corruption without a crash or power loss often means failing storage. Snapshots and recovery do not fix that.


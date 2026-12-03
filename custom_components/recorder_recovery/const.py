"""Constants for Recorder Recovery."""

from datetime import timedelta

DOMAIN = "recorder_recovery"

CONF_SNAPSHOT_DIR = "snapshot_dir"
CONF_SNAPSHOT_TIME = "snapshot_time"
CONF_SNAPSHOTS_KEPT = "snapshots_kept"
DEFAULT_SNAPSHOTS_KEPT = 1
# After the recorder's nightly purge (04:12), which is when HA usually finds a corrupt database.
DEFAULT_SNAPSHOT_TIME = "04:30:00"

WORK_DIR = "recorder_recovery_work"
SCAN_INTERVAL = timedelta(minutes=5)
FIRST_SNAPSHOT_DELAY = timedelta(minutes=10)

ISSUE_RECOVER = "recover"
ISSUE_CLEANUP = "cleanup"
ISSUE_SNAPSHOT_CORRUPT = "snapshot_corrupt"

# Incident status
DETECTED = "detected"
PREPARED = "prepared"
SWAPPED = "swapped"

"""Schedule the nightly sweep that drops emptied 115 transfer directories."""

import logging
import sqlite3
from datetime import datetime, timedelta


logger = logging.getLogger("db.migration.v50")
VERSION = "v50_temp_cleanup_schedule"
TEMP_CLEANUP_CRON = "40 4 * * *"


def apply(conn: sqlite3.Connection) -> None:
    """Register 115 临时目录清理 as a daily automation.

    Receiving into one directory per series leaves an empty shell behind every
    time 整理 moves the file out.  Nothing removed them before, so the temp root
    accumulated directories until ``_snapshot_temp``'s 20-directory walk could
    no longer reach the newest files.

    Deleting a directory is a write on 115, rate-limited to one every three
    seconds, so this runs once a night rather than on every organize.  Like
    v19 the first run is placed at the next occurrence: upgrading must not fire
    a sweep at startup.
    """

    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().astimezone()
    today = now.replace(hour=4, minute=40, second=0, microsecond=0)
    next_run = today if today > now else today + timedelta(days=1)
    conn.execute(
        """INSERT OR IGNORE INTO automation_schedule
           (id, cron, enabled, next_run_at, updated_at)
           VALUES (?, ?, 1, ?, ?)""",
        ("temp.cleanup", TEMP_CLEANUP_CRON, next_run.isoformat(), now.isoformat()),
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now.isoformat()),
    )

"""Rename the nightly 115 temp automation now that it organizes, not just sweeps."""

import logging
import sqlite3
from datetime import datetime, timedelta


logger = logging.getLogger("db.migration.v54")
VERSION = "v54_temp_organize_rename"
TEMP_ORGANIZE_CRON = "40 4 * * *"


def apply(conn: sqlite3.Connection) -> None:
    """Carry ``temp.cleanup`` over to ``temp.organize``, schedule and all.

    v50 registered a sweep that only deletes directories 整理 had already
    emptied.  Nothing ever emptied them: a season pack receives thirty files
    and only the one file its task selected is organized, so the temp root
    filled up with real content and the nightly sweep ran against nothing.
    The job now does the整理 itself and sweeps last, which makes it a different
    job under a name that no longer describes it.

    Renaming in place rather than dropping and re-seeding keeps the user's own
    cron and enabled flag, and keeps ``next_run_at`` where it was -- an upgrade
    must not fire a run at startup.  The insert is only for a fresh install
    that never had the v50 row.
    """

    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().astimezone()
    conn.execute(
        """UPDATE OR IGNORE automation_schedule SET id = 'temp.organize', updated_at = ?
           WHERE id = 'temp.cleanup'""",
        (now.isoformat(),),
    )
    conn.execute("DELETE FROM automation_schedule WHERE id = 'temp.cleanup'")
    today = now.replace(hour=4, minute=40, second=0, microsecond=0)
    next_run = today if today > now else today + timedelta(days=1)
    conn.execute(
        """INSERT OR IGNORE INTO automation_schedule
           (id, cron, enabled, next_run_at, updated_at)
           VALUES (?, ?, 1, ?, ?)""",
        ("temp.organize", TEMP_ORGANIZE_CRON, next_run.isoformat(), now.isoformat()),
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now.isoformat()),
    )

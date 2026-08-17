"""Recalculate persisted automation windows in the application local timezone."""

import logging
import sqlite3
from datetime import datetime

from croniter import croniter


logger = logging.getLogger("db.migration.v24")
VERSION = "v24_local_schedule_timezone"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().astimezone()
    rows = conn.execute(
        "SELECT id, cron FROM automation_schedule WHERE enabled = 1"
    ).fetchall()
    for row in rows:
        # A malformed cron expression must not abort startup: migrations run
        # inside Database.initialize(), and the only way to correct the row is
        # the console this service serves.  Leave the stored window untouched.
        try:
            next_run = croniter(row["cron"], now).get_next(datetime)
        except Exception as exc:
            logger.warning(
                "Skipping automation %s with unusable cron: %s",
                row["id"], type(exc).__name__,
            )
            continue
        if next_run.tzinfo is None:
            next_run = next_run.replace(tzinfo=now.tzinfo)
        conn.execute(
            "UPDATE automation_schedule SET next_run_at = ?, updated_at = ? WHERE id = ?",
            (next_run.isoformat(), now.isoformat(), row["id"]),
        )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now.isoformat()),
    )

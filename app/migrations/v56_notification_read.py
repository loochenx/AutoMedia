"""Remember how far down the notification bell has been read."""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v56")
VERSION = "v56_notification_read"


def apply(conn: sqlite3.Connection) -> None:
    """Add the singleton watermark the bell counts unread items against.

    The initial watermark is the moment of the upgrade rather than NULL.  A
    NULL one would count every failure the system has ever recorded, so the
    first thing a bell announcing「你该看一眼」would say is a wall of things
    that failed months ago and were dealt with long since — the one number it
    has would be wrong on the day it shipped.  Starting from now, the bell
    only ever speaks about failures nobody has been told about yet; the old
    ones are still on the dashboard and in 任务中心, where they always were.

    The timestamp is written with an explicit UTC offset instead of SQLite's
    CURRENT_TIMESTAMP: everything it gets compared against comes from
    ``iso()``, and a naive local-looking string would sort against those by
    the wrong number of hours.
    """

    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notification_read_state (
               id INTEGER PRIMARY KEY CHECK (id = 1),
               read_before DATETIME,
               updated_at DATETIME NOT NULL
           )"""
    )
    conn.execute(
        """INSERT OR IGNORE INTO notification_read_state
               (id, read_before, updated_at)
           VALUES (1, ?, ?)""",
        (now, now),
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now().astimezone().isoformat()),
    )

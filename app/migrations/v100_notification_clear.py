"""Remember which failure notifications have been cleared independently of job history."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v100_notification_clear"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE notification_read_state ADD COLUMN cleared_before DATETIME")
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)", (VERSION, datetime.now(timezone.utc).isoformat()))

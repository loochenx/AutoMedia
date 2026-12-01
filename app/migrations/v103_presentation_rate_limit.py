"""Persist the shared Drivemby observation cooldown across worker restarts."""

from datetime import datetime, timezone
import sqlite3


VERSION = "v103_presentation_rate_limit"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE presentation_rate_limit (
        id INTEGER PRIMARY KEY CHECK(id=1),
        retry_at TEXT NOT NULL,
        consecutive_limits INTEGER NOT NULL CHECK(consecutive_limits BETWEEN 1 AND 7)
    )""")
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)", (VERSION, datetime.now(timezone.utc).isoformat()))

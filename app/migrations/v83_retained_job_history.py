"""Clear presentation history without cascading into manual import recovery."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v83_retained_job_history"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE job_run ADD COLUMN history_hidden_at TEXT")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

"""Persist opt-in evidence and polling without changing historical task routing."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v74_drivemby_task_gate"


def apply(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)")}
    if "drivemby_gate_json" not in columns:
        conn.execute("ALTER TABLE pipeline_task ADD COLUMN drivemby_gate_json TEXT")
    conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

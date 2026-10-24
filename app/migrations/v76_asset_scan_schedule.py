"""Opt-in local scan schedules; existing roots stay disabled."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v76_asset_scan_schedule"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE asset_scan_schedule (
        root_id TEXT PRIMARY KEY REFERENCES asset_root(id),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
        interval_seconds INTEGER NOT NULL DEFAULT 900 CHECK(interval_seconds = 900),
        next_scan_at TEXT, updated_at TEXT NOT NULL
    )""")
    conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

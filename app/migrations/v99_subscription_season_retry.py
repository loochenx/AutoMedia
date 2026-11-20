"""Persist season refresh backoff independently from the last good schedule."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v99_subscription_season_retry"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE tmdb_season_retry (
        tmdb_id INTEGER NOT NULL,
        season INTEGER NOT NULL,
        attempts INTEGER NOT NULL,
        next_retry_at TEXT NOT NULL,
        PRIMARY KEY(tmdb_id,season)
    )""")
    conn.execute("INSERT INTO schema_migration VALUES (?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

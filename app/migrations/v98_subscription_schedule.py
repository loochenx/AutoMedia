"""Keep the complete TMDB season list independent of individual episode rows."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v98_subscription_schedule"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE subscription ADD COLUMN reconcile_token TEXT")
    conn.execute("""CREATE TABLE tmdb_subscription_schedule (
        tmdb_id INTEGER PRIMARY KEY,
        season_counts_json TEXT NOT NULL,
        last_aired_season INTEGER,
        status TEXT,
        fetched_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE tmdb_season_schedule (
        tmdb_id INTEGER NOT NULL,
        season INTEGER NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY(tmdb_id,season)
    )""")
    conn.execute("""CREATE INDEX subscription_task_history ON pipeline_task
        (subscription_id,updated_at DESC,id DESC) WHERE history_hidden_at IS NULL""")
    conn.execute("INSERT INTO schema_migration VALUES (?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

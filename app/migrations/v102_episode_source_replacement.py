"""Track alternate titles and link replacement jobs to their original receipts."""

from datetime import datetime, timezone
import sqlite3


VERSION = "v102_episode_source_replacement"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE subscription ADD COLUMN tmdb_english_title TEXT")
    conn.execute("ALTER TABLE pipeline_task ADD COLUMN replaces_task_id TEXT REFERENCES pipeline_task(id)")
    conn.execute(
        "CREATE UNIQUE INDEX idx_pipeline_replaces_task ON pipeline_task(replaces_task_id) "
        "WHERE replaces_task_id IS NOT NULL"
    )
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)", (VERSION, datetime.now(timezone.utc).isoformat()))

"""Local search schedule and short evidence trail. No change to transfer ownership."""
import sqlite3
from datetime import datetime, timezone

VERSION = "v121_episode_gap_search"


def apply(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM schema_migration WHERE version=?", (VERSION,)).fetchone():
        return
    conn.execute("""CREATE TABLE episode_gap_plan(
        task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id) ON DELETE CASCADE,
        next_search_at TEXT NOT NULL, last_search_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX episode_gap_due ON episode_gap_plan(next_search_at)")
    conn.execute("""CREATE TABLE episode_gap_search(
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES pipeline_task(id) ON DELETE CASCADE,
        source TEXT NOT NULL, query TEXT NOT NULL, scope TEXT NOT NULL,
        checked_at TEXT NOT NULL, hits INTEGER NOT NULL, status TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX episode_gap_recent ON episode_gap_search(task_id, id DESC)")
    conn.execute("INSERT INTO schema_migration(version,applied_at) VALUES(?,?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

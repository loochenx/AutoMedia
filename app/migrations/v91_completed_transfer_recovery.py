"""Keep the verified source for a completed-transfer recovery across restarts."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v91_completed_transfer_recovery"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE completed_transfer_recovery (
            task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id) ON DELETE CASCADE,
            task_version TEXT NOT NULL,
            transfer_id TEXT NOT NULL REFERENCES transfer_job(id),
            transfer_version TEXT NOT NULL,
            drive_id TEXT NOT NULL,
            file_id TEXT NOT NULL,
            source_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(drive_id, file_id)
        )"""
    )
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

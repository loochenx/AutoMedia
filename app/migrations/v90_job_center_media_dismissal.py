"""Dismiss a failed media task version without changing its business history."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v90_job_center_media_dismissal"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE job_center_media_dismissal (
            task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id) ON DELETE CASCADE,
            task_updated_at TEXT NOT NULL,
            cleared_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        "INSERT INTO schema_migration VALUES (?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

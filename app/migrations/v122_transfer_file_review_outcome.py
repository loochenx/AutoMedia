"""Retain scoped provider check outcomes without altering the original receipt."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v122_transfer_file_review_outcome"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE transfer_file_review_outcome (
            transfer_job_id TEXT PRIMARY KEY REFERENCES transfer_job(id) ON DELETE CASCADE,
            transfer_version TEXT NOT NULL,
            attempts INTEGER NOT NULL CHECK (attempts > 0),
            status TEXT NOT NULL CHECK (status IN ('pending','failed','unknown','temporary')),
            provider_status TEXT,
            reason TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            finished INTEGER NOT NULL CHECK (finished IN (0,1))
        )
    """)
    conn.execute("INSERT INTO schema_migration(version,applied_at) VALUES(?,?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

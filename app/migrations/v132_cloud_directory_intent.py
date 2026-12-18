"""Remember uncertain mkdir across jobs, responses lost and process restarts."""

import sqlite3
from app.contracts.episode_identity import utc_stamp


VERSION = "v132_cloud_directory_intent"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE cloud_directory_intent (
            drive_id TEXT NOT NULL,
            path TEXT NOT NULL,
            parent_cid TEXT NOT NULL,
            cid TEXT,
            created_at TEXT NOT NULL,
            verified_at TEXT,
            CHECK ((cid IS NULL)=(verified_at IS NULL)),
            PRIMARY KEY(drive_id,path)
        )"""
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

"""Explicit, single-file reuse authorization separate from provider submission."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v126_prior_download_reuse"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE episode_prior_download_reuse (
            task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id),
            operation_id TEXT NOT NULL UNIQUE,
            preview_sha256 TEXT NOT NULL,
            placeholder_id TEXT NOT NULL REFERENCES transfer_job(id),
            transfer_id TEXT NOT NULL REFERENCES transfer_job(id),
            transfer_version TEXT NOT NULL,
            request_sha256 TEXT NOT NULL,
            drive_id TEXT NOT NULL,
            file_id TEXT NOT NULL,
            observation_id TEXT NOT NULL UNIQUE REFERENCES episode_original_file_observation(id),
            claim_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (drive_id,file_id)
        )"""
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

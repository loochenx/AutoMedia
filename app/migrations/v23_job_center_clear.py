"""Persist the task-center media clear watermark."""

import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v23")
VERSION = "v23_job_center_clear"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS job_center_clear_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            media_cleared_before DATETIME,
            updated_at DATETIME NOT NULL
        );
        INSERT OR IGNORE INTO job_center_clear_state
            (id, media_cleared_before, updated_at)
        VALUES (1, NULL, CURRENT_TIMESTAMP);
        """
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now().isoformat()),
    )

"""Persist per-account 115 login source and read-only capability probes."""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v28")
VERSION = "v28_pan115_capability_probe"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS pan115_capability_probe (
            drive_id TEXT PRIMARY KEY,
            login_app TEXT NOT NULL DEFAULT 'web',
            credential_source TEXT,
            user_agent_configured BOOLEAN NOT NULL DEFAULT 0,
            account_state TEXT NOT NULL DEFAULT 'unknown',
            files_state TEXT NOT NULL DEFAULT 'unknown',
            folders_state TEXT NOT NULL DEFAULT 'unknown',
            receive_history_state TEXT NOT NULL DEFAULT 'unknown',
            share_receive_state TEXT NOT NULL DEFAULT 'unknown',
            last_error_code TEXT,
            checked_at DATETIME,
            next_check_at DATETIME,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY(drive_id) REFERENCES cloud_drive_instance(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_pan115_capability_checked
            ON pan115_capability_probe(checked_at DESC, drive_id);
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT OR IGNORE INTO pan115_capability_probe
           (drive_id, login_app, updated_at)
           SELECT id, 'web', ? FROM cloud_drive_instance WHERE kind = 'pan115'""",
        (now,),
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

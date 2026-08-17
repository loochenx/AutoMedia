"""Persist normalized 115 transfer-provider result fields."""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v26")
VERSION = "v26_transfer_provider_result"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    columns = {
        "provider_code": "TEXT",
        "provider_progress": "REAL",
        "provider_target_cid": "TEXT",
        "provider_file_refs_json": "TEXT",
        "provider_next_check_at": "DATETIME",
        "provider_message": "TEXT",
        "provider_checked_at": "DATETIME",
        "provider_unconfirmed_checks": "INTEGER NOT NULL DEFAULT 0",
        "provider_terminal_at": "DATETIME",
    }
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(transfer_job)").fetchall()
    }
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE transfer_job ADD COLUMN {name} {definition}")
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_transfer_provider_state
           ON transfer_job(provider_receive_state, state, updated_at)"""
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

"""Persist provider receive confirmation state for 115 transfers."""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v25")
VERSION = "v25_transfer_confirmation"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    columns = {
        "receive_phase": "TEXT NOT NULL DEFAULT 'submitted'",
        "provider_receive_state": "TEXT",
        "provider_receive_id": "TEXT",
        "receive_not_found_since": "DATETIME",
        "last_receive_checked_at": "DATETIME",
        "receive_check_count": "INTEGER NOT NULL DEFAULT 0",
    }
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(transfer_job)").fetchall()
    }
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE transfer_job ADD COLUMN {name} {definition}")
    task_columns = {
        "retry_transfer_id": "TEXT",
    }
    task_existing = {
        row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)").fetchall()
    }
    for name, definition in task_columns.items():
        if name not in task_existing:
            conn.execute(f"ALTER TABLE pipeline_task ADD COLUMN {name} {definition}")
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_transfer_receive_phase
           ON transfer_job(receive_phase, state, updated_at)"""
    )
    # Existing rows are historical.  Keep their outcome and expose a stable
    # phase for the new read model without waking any task.  ADD COLUMN above
    # already filled every existing row with 'submitted', so that is the value
    # this backfill has to match; a NULL/'' guard would never select a row.
    conn.execute(
        """UPDATE transfer_job
           SET receive_phase = CASE
               WHEN state = 'completed' THEN 'completed'
               WHEN state = 'failed' THEN 'failed'
               ELSE 'submitted'
           END
           WHERE receive_phase = 'submitted'"""
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

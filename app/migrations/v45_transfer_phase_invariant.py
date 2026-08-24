"""Repair the receive phase v40 could not have known would come back.

v40 restored the phase of terminal transfers on the assumption, stated in its
own docstring, that "the engine always writes ``state`` and ``receive_phase``
together".  Six failure branches did not: an offline-download submission that
115 never confirmed was written ``state='failed'`` alone, leaving the phase
reading 'submitted' -- the task center then showed a dead transfer as still
waiting to be received.

``PipelineStore.update_transfer`` now carries the state across whenever a
transfer reaches a terminal state, so no new row can drift.  This migration
repairs the rows written before it, exactly as v40 did.  Only terminal rows are
touched; in-flight transfers are left alone and no task is woken.
"""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v45")
VERSION = "v45_transfer_phase_invariant"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    cursor = conn.execute(
        """UPDATE transfer_job
           SET receive_phase = state
           WHERE receive_phase = 'submitted'
             AND state IN ('completed', 'failed')"""
    )
    logger.info("Restored the receive phase of %d stranded transfers", cursor.rowcount)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

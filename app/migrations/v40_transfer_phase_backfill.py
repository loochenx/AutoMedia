"""Repair the historical receive phase left unset by v25.

v25 added ``transfer_job.receive_phase`` with ``NOT NULL DEFAULT 'submitted'``
and then backfilled rows matching ``receive_phase IS NULL OR receive_phase =
''``.  ADD COLUMN had already written 'submitted' into every existing row, so
that guard never selected anything and historical transfers kept reporting
'submitted' through the task-center read model.

Only rows whose ``state`` is already terminal are touched.  The engine always
writes ``state`` and ``receive_phase`` together (a completed transfer gets
'completed', a failed one gets an explicit failure phase), so a terminal state
still carrying 'submitted' can only be a pre-v25 row.  In-flight transfers are
left untouched and no task is woken.
"""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v40")
VERSION = "v40_transfer_phase_backfill"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    cursor = conn.execute(
        """UPDATE transfer_job
           SET receive_phase = state
           WHERE receive_phase = 'submitted'
             AND state IN ('completed', 'failed')"""
    )
    logger.info("Restored the receive phase of %d historical transfers", cursor.rowcount)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

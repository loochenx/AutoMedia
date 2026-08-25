"""Free the episode slot held by a task the library settled from elsewhere.

``idx_pipeline_active_episode`` keeps one active task per (subscription,
season, episode) by excluding the terminal states from its predicate.  The new
``adopted`` state -- a task whose episode turned up by another route, such as a
season pack covering the whole show -- is terminal too, so an adopted task must
stop reserving the slot; otherwise the episode could never be fetched again if
it later disappeared from the library.

Only the index predicate changes.  No task is read, moved, or woken here:
adoption itself happens during reconciliation, where the library snapshot that
justifies it is at hand.
"""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v47")
VERSION = "v47_adopted_task_state"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    # Database.run_migrations owns the surrounding transaction.
    conn.execute("DROP INDEX IF EXISTS idx_pipeline_active_episode")
    conn.execute(
        """CREATE UNIQUE INDEX idx_pipeline_active_episode
           ON pipeline_task(subscription_id, season, episode)
           WHERE state NOT IN ('adopted', 'cancelled', 'completed')"""
    )
    logger.info("Rebuilt idx_pipeline_active_episode to release adopted tasks")
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

"""Remember which completed episodes have already been announced."""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v57")
VERSION = "v57_task_notified"


def _add_column(conn: sqlite3.Connection, statement: str) -> None:
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def apply(conn: sqlite3.Connection) -> None:
    """Mark a task as announced, so the Bot can batch by作品 instead of by集.

    The notice used to be sent inline the moment Emby confirmed one episode,
    which is why a pack landing sixteen episodes produced sixteen messages a
    minute apart in nothing but the episode number.  Batching needs to know
    which completions have already been spoken for, and a buffer held in the
    worker's memory would lose a pending batch on every restart -- deploys
    included.  A column survives that; the scheduler sweep reads it.

    Every already-completed task is backfilled rather than left NULL, for the
    same reason v56 started the bell's watermark at the upgrade instant: the
    first thing the new sweep would otherwise do is announce the entire
    history as if it had just landed.  ``updated_at`` is the moment that task
    reached 已入库, so the backfill also records roughly when it *was*
    announced, back when the announcement was inline.

    The index is partial.  Completed tasks accumulate forever and the sweep
    only ever wants the handful nobody has been told about, so restricting it
    to those rows keeps it near-empty in steady state.
    """

    logger.info("Applying migration %s...", VERSION)
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    _add_column(conn, "ALTER TABLE pipeline_task ADD COLUMN notified_at DATETIME")
    conn.execute(
        """UPDATE pipeline_task SET notified_at = updated_at
            WHERE state = 'completed' AND notified_at IS NULL""",
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_pipeline_task_unnotified
               ON pipeline_task(subscription_id, updated_at)
            WHERE notified_at IS NULL AND state = 'completed'""",
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

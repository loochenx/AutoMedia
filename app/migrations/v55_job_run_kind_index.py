"""Index job_run by kind so the maintenance page's per-operation lookup is cheap."""

import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v55")
VERSION = "v55_job_run_kind_index"


def apply(conn: sqlite3.Connection) -> None:
    """Add (kind, created_at DESC) to job_run.

    ``JobReadModel.operations`` answers「上次执行」with one lookup per
    catalogue entry — twelve of them, on a page that polls.  The existing
    indexes are keyed on (state, priority, …) and (module, updated_at), so
    every one of those twelve was a full scan; ``metadata_scrape`` alone
    grows a row per title in the library.

    The lookups filter on kind and order by created_at, which is exactly this
    index.  mode and target_id stay out of it: they only ever narrow within a
    kind, and a covering index over all three would pay for itself only on a
    table far larger than this one ever gets.
    """

    logger.info("Applying migration %s...", VERSION)
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_job_run_kind_created
             ON job_run(kind, created_at DESC)"""
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now().astimezone().isoformat()),
    )

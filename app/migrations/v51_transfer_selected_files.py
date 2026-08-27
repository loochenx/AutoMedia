"""Record which files of a share a transfer was told to receive.

Until now every receive took the whole share: ``Pan115Client.offload`` read the
share snapshot and handed 115 every root file id it found.  That is the right
default for a resource the search picked, which was chosen precisely because it
covers the episode.  It is the wrong one for a 7TB 连载合集 someone pastes by
hand to fill in four missing episodes.

The selection is a property of the receive request, not of the task: one
transfer serves every episode it carries (see ``transfer_job_task``), so the
file ids live here and are read back when the transfer is submitted.  A row
without them keeps the old whole-share behaviour, which is what every existing
transfer and every search-driven transfer still wants.
"""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v51")
VERSION = "v51_transfer_selected_files"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    try:
        conn.execute("ALTER TABLE transfer_job ADD COLUMN selected_file_ids_json TEXT")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

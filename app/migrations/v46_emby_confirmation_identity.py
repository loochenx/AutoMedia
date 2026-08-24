"""Give Emby confirmation something to check besides "a row exists".

``_confirm_emby`` used to accept any ``emby_episode_snapshot`` row for the
task's (tmdb, season, episode) as proof that the STRM it had just written was
in the library.  A snapshot row proves neither of the two things that claim
needs:

* **when** it was observed -- one E187 task completed at 08:09 against a row
  synced at 01:30, naming item 21356: an item older than the task's own file,
  and by then deleted from Emby.  The real file was later imported as an
  unnumbered stub, dropped by the sync, and reconciled into a duplicate task.
* **which file** it describes -- Emby may already serve a different release of
  that episode, and the task's own STRM may never have been read at all.

``synced_at`` answers the first question and was already stored.  This
migration adds the columns for the second: the file each snapshot row stands
for, and the moment a task wrote its STRM.  Existing rows keep NULL, which the
confirmation reads as "unknown" and falls back to the old presence test rather
than stranding a task that is already in flight.  The next library sync
replaces the snapshot wholesale and fills every path.
"""

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v46")
VERSION = "v46_emby_confirmation_identity"

_COLUMNS = (
    ("emby_episode_snapshot", "path", "TEXT"),
    ("emby_media_snapshot", "path", "TEXT"),
    ("pipeline_task", "strm_written_at", "DATETIME"),
)


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    # Database.run_migrations owns the surrounding transaction.
    for table, column, kind in _COLUMNS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column in existing:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        logger.info("Added %s.%s", table, column)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

"""Hold the STRM orphans a full generate found, so the UI can act on them.

A ``strm_generate`` preview compares the 115 media folder against the local
STRM tree; local ``.strm`` files with no cloud file behind them are orphans —
usually a leftover from a cloud move or delete, and each one shows up in Emby
as an episode that will not play.  The list has to survive the job that
produced it: ``job_run`` carries only ``metadata_json`` and 任务中心 offers
清空已完成, so a snapshot stored on the job row would disappear exactly when
the user went looking for it.  Orphans are a property of the library anyway,
not of one run.

Each preview replaces the whole table: an orphan the user cleaned up, or one
that came back because the cloud file returned, must not linger.
"""

import sqlite3
from datetime import datetime, timezone

VERSION = "v43_strm_orphan_snapshot"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS strm_orphan (
            path TEXT PRIMARY KEY,
            cloud_path TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT 'missing_cloud_file',
            scan_id TEXT NOT NULL DEFAULT '',
            detected_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strm_orphan_scan ON strm_orphan(scan_id)"
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

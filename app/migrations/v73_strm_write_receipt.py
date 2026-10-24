"""Keep the intended STRM hash from write time, never inferred from later reads."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v73_strm_write_receipt"


def apply(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)")}
    if "strm_expected_sha256" not in columns:
        conn.execute("ALTER TABLE pipeline_task ADD COLUMN strm_expected_sha256 TEXT")
    conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

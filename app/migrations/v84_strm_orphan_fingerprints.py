"""Bind orphan deletion to the exact file observed by its preview."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v84_strm_orphan_fingerprints"


def apply(conn: sqlite3.Connection) -> None:
    # Historical rows cannot authorize deletion until a new preview verifies them.
    conn.execute("ALTER TABLE strm_orphan ADD COLUMN fingerprint_json TEXT")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

"""Preserve exact local evidence when a task is adopted without new delivery."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v82_local_adoption"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE local_adoption_receipt (
        task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id),
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        scan_id TEXT NOT NULL REFERENCES asset_scan(id),
        asset_id TEXT NOT NULL REFERENCES media_asset(id),
        asset_version_id TEXT NOT NULL REFERENCES asset_version(id),
        path TEXT NOT NULL, sha256 TEXT NOT NULL,
        binding_version INTEGER NOT NULL, change_seq INTEGER NOT NULL,
        verified_at TEXT NOT NULL
    )""")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

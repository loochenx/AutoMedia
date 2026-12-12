"""External feeds have independent credentials, progress and retry windows."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v119_external_sources"


def apply(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM schema_migration WHERE version=?", (VERSION,)).fetchone():
        return
    conn.execute(
        """CREATE TABLE external_source (
            id TEXT PRIMARY KEY, name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('torznab','rss')),
            enabled INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
            address TEXT NOT NULL, credential_ref TEXT NOT NULL, token_configured INTEGER NOT NULL,
            caps_json TEXT, etag TEXT, last_modified TEXT,
            last_checked_at TEXT, last_success_at TEXT, next_run_at TEXT,
            error_code TEXT, failures INTEGER NOT NULL DEFAULT 0,
            last_result_count INTEGER NOT NULL DEFAULT 0, unsupported_count INTEGER NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE external_source_item (
            source_id TEXT NOT NULL REFERENCES external_source(id) ON DELETE CASCADE,
            link_hash TEXT NOT NULL,
            origin_id TEXT NOT NULL REFERENCES resource_origin(id) ON DELETE CASCADE,
            content_hash TEXT NOT NULL,
            PRIMARY KEY(source_id, link_hash)
        )"""
    )
    conn.execute("CREATE INDEX external_link_idx ON external_source_item(link_hash)")
    conn.execute("CREATE INDEX external_origin_idx ON external_source_item(origin_id)")
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?,?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

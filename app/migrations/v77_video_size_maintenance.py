"""Opt-in size maintenance and recoverable publication history; no media changes."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v77_video_size_maintenance"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE video_size_schedule (
        root_id TEXT PRIMARY KEY REFERENCES asset_root(id),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
        auto_publish INTEGER NOT NULL DEFAULT 0 CHECK(auto_publish IN (0, 1)),
        interval_seconds INTEGER NOT NULL DEFAULT 900 CHECK(interval_seconds = 900),
        renew_before_seconds INTEGER NOT NULL DEFAULT 604800 CHECK(renew_before_seconds = 604800),
        next_check_at TEXT, last_checked_at TEXT,
        verified_generation TEXT REFERENCES video_size_publication(generation),
        last_error TEXT, updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE video_size_publication (
        generation TEXT PRIMARY KEY, root_id TEXT NOT NULL REFERENCES asset_root(id),
        job_id TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK(state IN ('verified','prepared','switched','confirmed','superseded','failed')),
        bundle_sha256 TEXT NOT NULL, pointer_sha256 TEXT NOT NULL,
        base_pointer_sha256 TEXT, observed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        scope_count INTEGER NOT NULL, created_at TEXT NOT NULL,
        switched_at TEXT, confirmed_at TEXT, last_error TEXT
    )""")
    conn.execute("""CREATE UNIQUE INDEX video_size_pending_publication
        ON video_size_publication(root_id) WHERE state IN ('prepared','switched')""")
    conn.execute("CREATE INDEX video_size_publication_history ON video_size_publication(root_id, created_at DESC)")
    conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

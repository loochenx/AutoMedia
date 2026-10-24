"""Add a shadow catalog; no legacy state or media files are changed."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v75_shadow_asset_catalog"


def apply(conn: sqlite3.Connection) -> None:
    statements = [
        """CREATE TABLE asset_root (
            id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE,
            marker_sha256 TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
            binding_version INTEGER NOT NULL DEFAULT 1,
            change_seq INTEGER NOT NULL DEFAULT 0,
            health TEXT NOT NULL DEFAULT 'initializing', reason TEXT NOT NULL DEFAULT '',
            published_scan_id TEXT REFERENCES asset_scan(id),
            registered_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE asset_scan (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL REFERENCES asset_root(id),
            binding_version INTEGER NOT NULL, base_change_seq INTEGER NOT NULL,
            status TEXT NOT NULL, started_at TEXT NOT NULL, lease_until TEXT NOT NULL,
            finished_at TEXT, reason TEXT NOT NULL DEFAULT '',
            strm_count INTEGER NOT NULL DEFAULT 0, nfo_count INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE UNIQUE INDEX asset_scan_active ON asset_scan(root_id)
            WHERE status IN ('running', 'staged')""",
        "CREATE INDEX asset_scan_history ON asset_scan(root_id, started_at DESC, id)",
        """CREATE TABLE asset_scan_observation (
            scan_id TEXT NOT NULL REFERENCES asset_scan(id), path TEXT NOT NULL,
            observation_json TEXT NOT NULL, PRIMARY KEY(scan_id, path)
        )""",
        """CREATE TABLE asset_scan_issue (
            scan_id TEXT NOT NULL REFERENCES asset_scan(id), ordinal INTEGER NOT NULL,
            path TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(scan_id, ordinal)
        )""",
        """CREATE TABLE media_asset (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL REFERENCES asset_root(id),
            path TEXT NOT NULL, current_version_id TEXT REFERENCES asset_version(id),
            state TEXT NOT NULL DEFAULT 'present',
            first_seen_scan_id TEXT NOT NULL REFERENCES asset_scan(id),
            last_seen_scan_id TEXT NOT NULL REFERENCES asset_scan(id),
            missing_since TEXT, missing_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE(root_id, path)
        )""",
        """CREATE TABLE asset_version (
            id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES media_asset(id),
            fingerprint TEXT NOT NULL, observation_json TEXT NOT NULL,
            scan_id TEXT NOT NULL REFERENCES asset_scan(id), created_at TEXT NOT NULL,
            UNIQUE(asset_id, fingerprint)
        )""",
        "CREATE INDEX media_asset_root_state ON media_asset(root_id, state, path)",
    ]
    for statement in statements:
        conn.execute(statement)
    conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

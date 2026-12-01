"""Store verified native file facts independently of mutable episode mappings."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = 'v115_episode_inventory_projection'
LEGACY_VERSION = "v108_episode_inventory_projection"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_inventory_backfill (
        root_id TEXT PRIMARY KEY REFERENCES asset_root(id),
        scan_id TEXT NOT NULL REFERENCES asset_scan(id),
        after_path TEXT,
        completed_at TEXT
    )''')
    conn.execute('''CREATE TABLE episode_inventory_asset (
        asset_version_id TEXT NOT NULL REFERENCES asset_version(id),
        binding_version INTEGER NOT NULL CHECK(binding_version>0),
        scan_id TEXT NOT NULL REFERENCES asset_scan(id),
        tmdb_id INTEGER NOT NULL CHECK(tmdb_id>0),
        season INTEGER NOT NULL CHECK(season>=0),
        episode INTEGER NOT NULL CHECK(episode>0),
        sha256 TEXT NOT NULL CHECK(length(sha256)=64),
        PRIMARY KEY(asset_version_id,binding_version)
    ) WITHOUT ROWID''')
    conn.execute('''CREATE TABLE episode_inventory_reuse (
        task_id TEXT PRIMARY KEY REFERENCES local_adoption_receipt(task_id),
        episode_id TEXT NOT NULL REFERENCES episode_identity(id),
        asset_version_id TEXT NOT NULL REFERENCES asset_version(id),
        binding_version INTEGER NOT NULL,
        FOREIGN KEY(asset_version_id,binding_version) REFERENCES episode_inventory_asset(asset_version_id,binding_version)
    )''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)', (VERSION, utc_stamp()))

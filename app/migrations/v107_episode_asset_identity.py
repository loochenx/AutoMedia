"""Index versioned inventory by stable content without changing old receipts."""
import sqlite3
from datetime import datetime,timezone

VERSION='v107_episode_asset_identity'
LEGACY_VERSION = "v100_episode_asset_identity"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_asset_identity(
        asset_version_id TEXT PRIMARY KEY REFERENCES asset_version(id),
        episode_id TEXT NOT NULL REFERENCES episode_identity(id),
        output_tmdb_id INTEGER NOT NULL CHECK(output_tmdb_id>0),output_season INTEGER NOT NULL CHECK(output_season>=0),
        output_episode INTEGER NOT NULL CHECK(output_episode>0),created_at TEXT NOT NULL)''')
    conn.execute('CREATE INDEX episode_asset_content ON episode_asset_identity(episode_id,asset_version_id)')
    conn.execute('''CREATE TABLE episode_asset_identity_evidence(
        asset_version_id TEXT NOT NULL REFERENCES episode_asset_identity(asset_version_id),
        evidence_kind TEXT NOT NULL CHECK(evidence_kind IN('delivery','scan','adoption','reuse')),
        evidence_id TEXT NOT NULL,proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),
        proof_sha256 TEXT NOT NULL,created_at TEXT NOT NULL,
        PRIMARY KEY(asset_version_id,evidence_kind,evidence_id))''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

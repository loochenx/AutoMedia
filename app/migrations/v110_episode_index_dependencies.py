"""Track the provider namespaces actually used by each finite index variant."""
import sqlite3
from datetime import datetime,timezone

VERSION='v110_episode_index_dependencies'
LEGACY_VERSION = "v103_episode_index_dependencies"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_index_variant_owner(
        snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),variant_id TEXT NOT NULL,
        tmdb_id INTEGER NOT NULL REFERENCES episode_external_series(tmdb_id),PRIMARY KEY(snapshot_id,variant_id,tmdb_id))''')
    conn.execute('''CREATE TABLE episode_index_derivation(
        snapshot_id TEXT PRIMARY KEY REFERENCES episode_index_snapshot(id),protocol INTEGER NOT NULL CHECK(protocol=1))''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

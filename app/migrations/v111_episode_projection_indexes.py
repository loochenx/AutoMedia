"""Cover finite identity projections without scanning all variant rows."""
import sqlite3
from app.contracts.episode_identity import utc_stamp

VERSION='v111_episode_projection_indexes'
LEGACY_VERSION = "v104_episode_projection_indexes"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE INDEX episode_index_variant_content ON episode_index_variant(episode_id,snapshot_id,scheme,variant_id,season,episode) WHERE episode_id IS NOT NULL')
    conn.execute('CREATE INDEX episode_index_entry_content ON episode_index_entry(episode_id,snapshot_id,scheme,season,episode)')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,utc_stamp()))

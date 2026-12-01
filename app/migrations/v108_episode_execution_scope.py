"""Activation is explicit per work; adding the schema never activates it."""
import sqlite3
from datetime import datetime,timezone

VERSION='v108_episode_execution_scope'
LEGACY_VERSION = "v101_episode_execution_scope"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_execution_scope(
        series_id TEXT PRIMARY KEY REFERENCES episode_series(id),
        state TEXT NOT NULL CHECK(state IN('preparing','enabled','blocked')),
        revision INTEGER NOT NULL CHECK(revision>0),
        enabled_snapshot_id TEXT REFERENCES episode_index_snapshot(id),updated_at TEXT NOT NULL)''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

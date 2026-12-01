"""Retain immutable provider observations separately from approved episode maps."""
import sqlite3
from datetime import datetime, timezone

VERSION = 'v105_episode_provider_observations'
LEGACY_VERSION = "v98_episode_provider_observations"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_provider_snapshot(
        id TEXT PRIMARY KEY,tmdb_id INTEGER NOT NULL CHECK(tmdb_id>0),
        revision INTEGER NOT NULL CHECK(revision>0),observation_json TEXT NOT NULL CHECK(json_valid(observation_json)),
        observation_sha256 TEXT NOT NULL,complete INTEGER NOT NULL CHECK(complete IN (0,1)),
        fetched_at TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(tmdb_id,revision))''')
    conn.execute('''CREATE TABLE episode_provider_head(
        tmdb_id INTEGER PRIMARY KEY CHECK(tmdb_id>0),revision INTEGER NOT NULL CHECK(revision>0),
        snapshot_id TEXT NOT NULL REFERENCES episode_provider_snapshot(id))''')
    conn.execute('''CREATE TABLE episode_provider_episode(
        snapshot_id TEXT NOT NULL REFERENCES episode_provider_snapshot(id),
        tmdb_id INTEGER NOT NULL CHECK(tmdb_id>0),season INTEGER NOT NULL CHECK(season>=0),
        episode INTEGER NOT NULL CHECK(episode>0),provider_id INTEGER CHECK(provider_id>0),
        title TEXT,air_date TEXT,state TEXT NOT NULL CHECK(state IN ('observed','conflict')),
        PRIMARY KEY(snapshot_id,season,episode))''')
    conn.execute("""CREATE TABLE episode_index_variant(
        snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),variant_id TEXT NOT NULL,
        scheme TEXT NOT NULL CHECK(scheme IN ('continuous','seasonal')),
        season INTEGER NOT NULL CHECK(season>=0),episode INTEGER NOT NULL CHECK(episode>0),
        episode_id TEXT REFERENCES episode_identity(id),reason TEXT,
        PRIMARY KEY(snapshot_id,variant_id,scheme,season,episode),
        CHECK((episode_id IS NOT NULL AND reason IS NULL) OR (episode_id IS NULL AND reason IS NOT NULL)))""")
    conn.execute('CREATE INDEX episode_index_variant_number ON episode_index_variant(snapshot_id,season,episode,scheme)')
    conn.execute("""CREATE TABLE episode_index_selection(
        series_id TEXT NOT NULL REFERENCES episode_series(id),scheme TEXT NOT NULL CHECK(scheme IN ('continuous','seasonal')),
        variant_id TEXT NOT NULL,chosen_by TEXT NOT NULL CHECK(chosen_by IN ('user','auto','native')),
        revision INTEGER NOT NULL CHECK(revision>0),updated_at TEXT NOT NULL,PRIMARY KEY(series_id,scheme))""")
    conn.execute("""CREATE TABLE episode_mapping_issue(
        tmdb_id INTEGER NOT NULL,season INTEGER NOT NULL,episode INTEGER NOT NULL,
        series_id TEXT NOT NULL REFERENCES episode_series(id),
        observation_id TEXT NOT NULL REFERENCES episode_provider_snapshot(id),
        previous_episode_id TEXT REFERENCES episode_identity(id),error_code TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('open','resolved')),revision INTEGER NOT NULL CHECK(revision>0),
        updated_at TEXT NOT NULL,PRIMARY KEY(tmdb_id,season,episode))""")
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

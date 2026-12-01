"""Retain identities and association audit through explicit merge/withdrawal."""
import sqlite3
from datetime import datetime,timezone

VERSION='v109_episode_association'
LEGACY_VERSION = "v102_episode_association"


def apply(conn: sqlite3.Connection) -> None:
    # Provider episode IDs may occur in explicitly associated native namespaces.
    # Writers still require a confirmed relationship before sharing an identity.
    conn.execute('DROP INDEX episode_external_alias_provider')
    conn.execute('''CREATE UNIQUE INDEX episode_external_alias_provider_namespace
        ON episode_external_alias(tmdb_id,tmdb_episode_id) WHERE tmdb_episode_id IS NOT NULL AND state='active' ''')
    conn.execute('''CREATE INDEX episode_external_alias_provider
        ON episode_external_alias(tmdb_episode_id) WHERE tmdb_episode_id IS NOT NULL AND state='active' ''')
    conn.execute('''CREATE TABLE episode_series_association(
        id TEXT PRIMARY KEY,primary_series_id TEXT NOT NULL REFERENCES episode_series(id),
        secondary_series_id TEXT NOT NULL REFERENCES episode_series(id),secondary_tmdb_id INTEGER NOT NULL,
        primary_tmdb_id INTEGER NOT NULL,revision INTEGER NOT NULL CHECK(revision>0),
        state TEXT NOT NULL CHECK(state IN('active','withdrawn')),request_sha256 TEXT NOT NULL,
        before_json TEXT NOT NULL CHECK(json_valid(before_json)),applied_json TEXT NOT NULL CHECK(json_valid(applied_json)),
        created_at TEXT NOT NULL,updated_at TEXT NOT NULL)''')
    conn.execute("CREATE UNIQUE INDEX episode_association_active ON episode_series_association(secondary_tmdb_id) WHERE state='active'")
    conn.execute('''CREATE TABLE episode_content_redirect(
        episode_id TEXT PRIMARY KEY REFERENCES episode_identity(id),
        canonical_episode_id TEXT NOT NULL REFERENCES episode_identity(id),
        association_id TEXT NOT NULL REFERENCES episode_series_association(id),
        state TEXT NOT NULL CHECK(state IN('active','withdrawn')),updated_at TEXT NOT NULL,
        CHECK(episode_id!=canonical_episode_id))''')
    conn.execute('''CREATE INDEX episode_redirect_target ON episode_content_redirect(canonical_episode_id,state,episode_id)''')
    conn.execute('''CREATE TABLE episode_mapping_rematch(
        task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id),subscription_id TEXT NOT NULL REFERENCES subscription(id),
        association_id TEXT NOT NULL REFERENCES episode_series_association(id),
        state TEXT NOT NULL CHECK(state IN('pending','queued')),updated_at TEXT NOT NULL)''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

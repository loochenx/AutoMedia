"""Add identity foundations without rewriting any existing business facts."""
import sqlite3
from datetime import datetime, timezone

VERSION = "v95_episode_identity"


def apply(conn: sqlite3.Connection) -> None:
    statements = [
        """CREATE TABLE episode_identity_runtime (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), protocol INTEGER NOT NULL CHECK(protocol=1),
            execution_enabled INTEGER NOT NULL DEFAULT 0 CHECK(execution_enabled IN (0,1)))""",
        "INSERT INTO episode_identity_runtime VALUES(1,1,0)",
        """CREATE TABLE episode_series (
            id TEXT PRIMARY KEY, primary_tmdb_id INTEGER CHECK(primary_tmdb_id>0),
            revision INTEGER NOT NULL DEFAULT 0 CHECK(revision>=0), active_snapshot_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
        """CREATE TABLE episode_external_series (
            tmdb_id INTEGER PRIMARY KEY CHECK(tmdb_id>0),
            series_id TEXT NOT NULL REFERENCES episode_series(id),
            evidence_kind TEXT NOT NULL CHECK(evidence_kind IN ('native','external_id','manual')),
            created_at TEXT NOT NULL)""",
        "CREATE INDEX episode_external_series_owner ON episode_external_series(series_id,tmdb_id)",
        """CREATE TABLE episode_identity (
            id TEXT PRIMARY KEY, series_id TEXT NOT NULL REFERENCES episode_series(id),
            kind TEXT NOT NULL CHECK(kind IN ('main','special')), created_at TEXT NOT NULL)""",
        "CREATE INDEX episode_identity_owner ON episode_identity(series_id,id)",
        """CREATE TABLE episode_external_alias (
            tmdb_id INTEGER NOT NULL REFERENCES episode_external_series(tmdb_id),
            season INTEGER NOT NULL CHECK(season>=0), episode INTEGER NOT NULL CHECK(episode>0),
            tmdb_episode_id INTEGER CHECK(tmdb_episode_id>0),
            episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            state TEXT NOT NULL CHECK(state IN ('active','withdrawn','conflict')),
            evidence_kind TEXT NOT NULL CHECK(evidence_kind IN ('native','external_id','manual')),
            updated_at TEXT NOT NULL, PRIMARY KEY(tmdb_id,season,episode))""",
        "CREATE UNIQUE INDEX episode_external_alias_provider ON episode_external_alias(tmdb_episode_id) WHERE tmdb_episode_id IS NOT NULL AND state='active'",
        "CREATE INDEX episode_external_alias_identity ON episode_external_alias(episode_id,state,tmdb_id)",
        """CREATE TABLE episode_index_snapshot (
            id TEXT PRIMARY KEY, series_id TEXT NOT NULL REFERENCES episode_series(id),
            revision INTEGER NOT NULL CHECK(revision>0),
            manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json)),
            fetched_at TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('published','withdrawn')),
            created_at TEXT NOT NULL, UNIQUE(series_id,revision))""",
        """CREATE TABLE episode_index_entry (
            snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),
            scheme TEXT NOT NULL CHECK(scheme IN ('continuous','seasonal')),
            season INTEGER NOT NULL CHECK(season>=0), episode INTEGER NOT NULL CHECK(episode>0),
            episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            PRIMARY KEY(snapshot_id,scheme,season,episode), UNIQUE(snapshot_id,scheme,episode_id))""",
        "CREATE INDEX episode_index_number ON episode_index_entry(snapshot_id,episode,season,episode_id)",
        """CREATE TABLE episode_source_resolution (
            origin_id TEXT NOT NULL REFERENCES resource_origin(id),
            series_id TEXT NOT NULL REFERENCES episode_series(id),
            claim_season INTEGER NOT NULL CHECK(claim_season>=-1),
            claim_episode INTEGER NOT NULL CHECK(claim_episode>0),
            snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),
            source_sha256 TEXT NOT NULL, confirmed_by TEXT NOT NULL CHECK(confirmed_by IN ('resolver','user','file')),
            proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),
            proof_sha256 TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('resolved','ambiguous','metadata_incomplete','conflict','excluded')),
            updated_at TEXT NOT NULL, PRIMARY KEY(origin_id,series_id,claim_season,claim_episode))""",
        """CREATE TABLE episode_task_binding (
            task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id),
            episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),
            output_tmdb_id INTEGER NOT NULL CHECK(output_tmdb_id>0),
            output_season INTEGER NOT NULL CHECK(output_season>=0),
            output_episode INTEGER NOT NULL CHECK(output_episode>0), created_at TEXT NOT NULL)""",
        "CREATE INDEX episode_task_identity ON episode_task_binding(episode_id,task_id)",
        """CREATE TABLE episode_reservation_binding (
            reservation_id TEXT PRIMARY KEY REFERENCES delivery_reservation(id),
            episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            scope_sha256 TEXT NOT NULL, policy_sha256 TEXT NOT NULL,
            UNIQUE(episode_id,scope_sha256,policy_sha256))""",
        """CREATE TABLE episode_reservation_proof (
            reservation_id TEXT NOT NULL REFERENCES delivery_reservation(id),
            task_id TEXT NOT NULL REFERENCES pipeline_task(id),
            proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),
            proof_sha256 TEXT NOT NULL, PRIMARY KEY(reservation_id,task_id))""",
        """CREATE TABLE episode_identity_event (
            id TEXT PRIMARY KEY, series_id TEXT NOT NULL REFERENCES episode_series(id),
            kind TEXT NOT NULL, detail_json TEXT NOT NULL CHECK(json_valid(detail_json)),
            created_at TEXT NOT NULL)""",
    ]
    for statement in statements:
        conn.execute(statement)
    conn.execute("INSERT INTO schema_migration VALUES (?,?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

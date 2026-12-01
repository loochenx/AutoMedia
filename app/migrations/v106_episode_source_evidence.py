"""Separate immutable source statements, interpretations and original file facts."""
import sqlite3
from datetime import datetime, timezone

VERSION = 'v106_episode_source_evidence'
LEGACY_VERSION = "v99_episode_source_evidence"


def apply(conn: sqlite3.Connection) -> None:
    statements = [
        'CREATE INDEX episode_variant_identity ON episode_index_variant(snapshot_id,episode_id,scheme,season,episode)',
        '''CREATE TABLE episode_source_statement(
            id TEXT PRIMARY KEY,origin_id TEXT NOT NULL REFERENCES resource_origin(id),
            series_id TEXT NOT NULL REFERENCES episode_series(id),work_scope TEXT NOT NULL,
            title TEXT NOT NULL,claim_season INTEGER NOT NULL CHECK(claim_season>=-1),
            episodes_json TEXT NOT NULL CHECK(json_valid(episodes_json)),excluded INTEGER NOT NULL CHECK(excluded IN(0,1)),
            source_sha256 TEXT NOT NULL,parser_version INTEGER NOT NULL,original_json TEXT NOT NULL CHECK(json_valid(original_json)),created_at TEXT NOT NULL,
            UNIQUE(origin_id,series_id,work_scope,claim_season,source_sha256))''',
        '''CREATE TABLE episode_source_statement_head(
            origin_id TEXT NOT NULL REFERENCES resource_origin(id),series_id TEXT NOT NULL REFERENCES episode_series(id),
            work_scope TEXT NOT NULL,claim_season INTEGER NOT NULL CHECK(claim_season>=-1),
            statement_id TEXT NOT NULL REFERENCES episode_source_statement(id),
            revision INTEGER NOT NULL CHECK(revision>0),active INTEGER NOT NULL CHECK(active IN(0,1)),
            updated_at TEXT NOT NULL,PRIMARY KEY(origin_id,series_id,work_scope,claim_season))''',
        'CREATE UNIQUE INDEX episode_statement_active_id ON episode_source_statement_head(statement_id)',
        'CREATE INDEX episode_statement_scope ON episode_source_statement_head(series_id,active,origin_id)',
        '''CREATE TABLE episode_statement_choice(
            statement_id TEXT NOT NULL REFERENCES episode_source_statement(id),claim_episode INTEGER NOT NULL CHECK(claim_episode>0),
            mode TEXT NOT NULL CHECK(mode IN('auto','native','continuous','seasonal')),
            variant_id TEXT,source_tmdb_id INTEGER,updated_at TEXT NOT NULL,PRIMARY KEY(statement_id,claim_episode))''',
        '''CREATE TABLE episode_statement_resolution(
            statement_id TEXT NOT NULL REFERENCES episode_source_statement(id),claim_episode INTEGER NOT NULL CHECK(claim_episode>0),
            snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),
            state TEXT NOT NULL CHECK(state IN('resolved','ambiguous','metadata_incomplete','conflict','excluded')),
            confirmed_by TEXT NOT NULL CHECK(confirmed_by IN('resolver','user','file')),
            proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),proof_sha256 TEXT NOT NULL,updated_at TEXT NOT NULL,
            PRIMARY KEY(statement_id,claim_episode))''',
        '''CREATE TABLE episode_original_file_observation(
            id TEXT PRIMARY KEY,resource_id TEXT NOT NULL REFERENCES resource_item(id),
            statement_id TEXT NOT NULL REFERENCES episode_source_statement(id),
            transfer_job_id TEXT REFERENCES transfer_job(id),stage TEXT NOT NULL CHECK(stage IN('share','received')),
            files_json TEXT NOT NULL CHECK(json_valid(files_json)),files_sha256 TEXT NOT NULL,
            source_claim_json TEXT NOT NULL CHECK(json_valid(source_claim_json)),
            complete INTEGER NOT NULL CHECK(complete IN(0,1)),created_at TEXT NOT NULL)''',
        '''CREATE TABLE episode_statement_target(
            statement_id TEXT NOT NULL,claim_episode INTEGER NOT NULL,
            episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            PRIMARY KEY(statement_id,claim_episode),
            FOREIGN KEY(statement_id,claim_episode) REFERENCES episode_statement_resolution(statement_id,claim_episode))''',
        'CREATE INDEX episode_statement_content ON episode_statement_target(episode_id,statement_id,claim_episode)',
        '''CREATE TABLE episode_acquisition_conflict(
            resource_id TEXT NOT NULL REFERENCES resource_item(id),episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            observation_id TEXT NOT NULL REFERENCES episode_original_file_observation(id),
            error_code TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN('open','resolved')),
            revision INTEGER NOT NULL CHECK(revision>0),updated_at TEXT NOT NULL,PRIMARY KEY(resource_id,episode_id))''',
        '''CREATE TABLE episode_task_file_evidence(
            task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id),observation_id TEXT NOT NULL REFERENCES episode_original_file_observation(id),
            file_id TEXT NOT NULL,episode_id TEXT NOT NULL REFERENCES episode_identity(id),
            proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),proof_sha256 TEXT NOT NULL,created_at TEXT NOT NULL)''',
        '''CREATE TABLE episode_source_projection(
            series_id TEXT PRIMARY KEY REFERENCES episode_series(id),index_revision INTEGER NOT NULL,
            after_origin_id TEXT,started_at TEXT NOT NULL,since_at TEXT,completed_at TEXT,updated_at TEXT NOT NULL)''',
        '''CREATE TABLE episode_source_projection_issue(
            origin_id TEXT NOT NULL REFERENCES resource_origin(id),series_id TEXT NOT NULL REFERENCES episode_series(id),
            error_code TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(origin_id,series_id))''',
    ]
    for statement in statements:
        conn.execute(statement)
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))

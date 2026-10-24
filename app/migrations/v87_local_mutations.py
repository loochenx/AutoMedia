"""Durable facts for local maintenance writes, separate from delivery receipts."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v87_local_mutations"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE local_mutation_intent (
        id TEXT PRIMARY KEY, root_id TEXT NOT NULL REFERENCES asset_root(id),
        root_path TEXT NOT NULL, binding_version INTEGER NOT NULL,
        marker_sha256 TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
        path TEXT NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('write','delete')),
        before_json TEXT, expected_sha256 TEXT, expected_size INTEGER,
        base_version_id TEXT REFERENCES asset_version(id), owner_id TEXT,
        owner_session TEXT NOT NULL, prepared_change_seq INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('prepared','applied','no_change','conflict')),
        error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE UNIQUE INDEX local_mutation_active_path
        ON local_mutation_intent(root_id,path) WHERE state='prepared'""")
    conn.execute("""CREATE INDEX local_mutation_root_state
        ON local_mutation_intent(root_id,state,updated_at DESC,id)""")
    conn.execute("""CREATE INDEX local_mutation_version_source
        ON local_mutation_intent(root_id,path,expected_sha256,state)""")
    conn.execute("""CREATE TABLE asset_refresh_retry (
        root_id TEXT PRIMARY KEY REFERENCES asset_root(id),
        binding_version INTEGER NOT NULL, change_seq INTEGER NOT NULL,
        next_attempt_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("INSERT INTO schema_migration VALUES (?,?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

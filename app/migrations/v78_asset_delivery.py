"""Add the disabled-by-default R3 asset delivery transaction boundary."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v78_asset_delivery"


def _add_column(conn: sqlite3.Connection, name: str, definition: str) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)")}
    if name not in columns:
        conn.execute(f"ALTER TABLE pipeline_task ADD COLUMN {name} {definition}")


def apply(conn: sqlite3.Connection) -> None:
    # Existing tasks retain the old completion path. Merely installing this
    # migration cannot route a task through asset delivery.
    _add_column(conn, "completion_policy", "TEXT NOT NULL DEFAULT 'legacy_emby'")
    _add_column(conn, "business_stage", "TEXT")
    _add_column(conn, "asset_delivery_status", "TEXT NOT NULL DEFAULT 'not_applicable'")
    _add_column(conn, "delivery_intent_id", "TEXT")
    _add_column(conn, "delivery_receipt_id", "TEXT")
    _add_column(conn, "frozen_cloud_root", "TEXT")
    _add_column(conn, "expected_relative_path", "TEXT")
    # v74 captured an opt-in Drivemby gate on the task itself. Those tasks
    # still require both the old Emby confirmation and the frozen gate; the
    # new default must not relabel that historical contract as Emby-only.
    task_columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)")}
    if "drivemby_gate_json" in task_columns:
        conn.execute("""UPDATE pipeline_task SET completion_policy = 'legacy_dual'
            WHERE drivemby_gate_json IS NOT NULL AND completion_policy = 'legacy_emby'""")

    conn.execute("""CREATE TABLE artifact_write_intent (
        id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        path TEXT NOT NULL,
        cloud_root TEXT NOT NULL,
        binding_version INTEGER NOT NULL,
        prepared_change_seq INTEGER NOT NULL,
        committed_change_seq INTEGER,
        base_version_id TEXT REFERENCES asset_version(id),
        expected_sha256 TEXT NOT NULL,
        expected_size INTEGER NOT NULL,
        drive_id TEXT NOT NULL,
        cloud_path TEXT NOT NULL,
        cloud_file_id TEXT NOT NULL,
        pickcode_sha256 TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('prepared','committed','conflict')),
        error_code TEXT,
        created_at TEXT NOT NULL,
        committed_at TEXT,
        UNIQUE(root_id, path, prepared_change_seq)
    )""")
    conn.execute("""CREATE UNIQUE INDEX artifact_write_path_active
        ON artifact_write_intent(root_id, path) WHERE state = 'prepared'""")
    conn.execute("""CREATE INDEX artifact_write_recovery
        ON artifact_write_intent(state, created_at, id)""")

    conn.execute("""CREATE TABLE artifact_write_claim (
        intent_id TEXT NOT NULL REFERENCES artifact_write_intent(id),
        task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
        transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
        frozen_task_state TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        PRIMARY KEY(intent_id, task_id)
    )""")

    conn.execute("""CREATE TABLE asset_delivery_receipt (
        id TEXT PRIMARY KEY,
        intent_id TEXT NOT NULL REFERENCES artifact_write_intent(id),
        task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
        transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
        asset_id TEXT NOT NULL REFERENCES media_asset(id),
        asset_version_id TEXT NOT NULL REFERENCES asset_version(id),
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        path TEXT NOT NULL,
        expected_sha256 TEXT NOT NULL,
        drive_id TEXT NOT NULL,
        cloud_path TEXT NOT NULL,
        cloud_root TEXT NOT NULL,
        cloud_file_id TEXT NOT NULL,
        binding_version INTEGER NOT NULL,
        change_seq INTEGER NOT NULL,
        completion_policy TEXT NOT NULL CHECK(completion_policy = 'asset_delivery_v1'),
        verified_at TEXT NOT NULL,
        committed_at TEXT NOT NULL,
        UNIQUE(intent_id, task_id)
    )""")
    conn.execute("CREATE INDEX asset_delivery_by_version ON asset_delivery_receipt(asset_version_id)")

    conn.execute("""CREATE TABLE video_size_collection_intent (
        id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        asset_version_id TEXT NOT NULL UNIQUE REFERENCES asset_version(id),
        source_receipt_id TEXT NOT NULL REFERENCES asset_delivery_receipt(id),
        path TEXT NOT NULL,
        strm_sha256 TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','running','completed','failed')),
        job_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX video_size_collection_pending
        ON video_size_collection_intent(state, created_at, id)""")

    conn.execute("""CREATE TABLE presentation_observation (
        id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        asset_version_id TEXT NOT NULL UNIQUE REFERENCES asset_version(id),
        source_receipt_id TEXT NOT NULL REFERENCES asset_delivery_receipt(id),
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','indexed','reauth_required','binding_changed',
                            'manual_review','not_configured')),
        job_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX presentation_observation_pending
        ON presentation_observation(state, created_at, id)""")

    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

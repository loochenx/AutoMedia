"""Add durable cross-subscription reservations before provider side effects."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v79_delivery_reservation"


def _add_task_column(conn: sqlite3.Connection, name: str, definition: str) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_task)")}
    if name not in columns:
        conn.execute(f"ALTER TABLE pipeline_task ADD COLUMN {name} {definition}")


def apply(conn: sqlite3.Connection) -> None:
    _add_task_column(conn, "delivery_reservation_id", "TEXT")
    conn.execute("""CREATE TABLE delivery_reservation (
        id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL REFERENCES asset_root(id),
        binding_version INTEGER NOT NULL,
        drive_id TEXT NOT NULL,
        identity_key TEXT NOT NULL,
        media_kind TEXT NOT NULL CHECK(media_kind IN ('movie','tv')),
        tmdb_id INTEGER NOT NULL,
        season INTEGER,
        episode INTEGER,
        version_intent TEXT NOT NULL,
        chosen_source_sha256 TEXT NOT NULL,
        owner_task_id TEXT,
        phase TEXT NOT NULL CHECK(phase IN (
            'reserved','bound','reconcile_required','submitted','completed','failed'
        )),
        transfer_job_id TEXT REFERENCES transfer_job(id),
        attempt_generation INTEGER NOT NULL DEFAULT 1,
        submit_attempt_count INTEGER NOT NULL DEFAULT 0,
        submission_started_at TEXT,
        lease_owner TEXT,
        lease_until TEXT,
        last_error_code TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(root_id,binding_version,drive_id,identity_key,version_intent)
    )""")
    conn.execute("""CREATE INDEX delivery_reservation_recovery
        ON delivery_reservation(phase, updated_at, id)""")
    conn.execute("""CREATE INDEX delivery_reservation_transfer
        ON delivery_reservation(transfer_job_id)""")
    conn.execute("""CREATE TABLE delivery_reservation_claim (
        reservation_id TEXT NOT NULL REFERENCES delivery_reservation(id),
        task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
        subscription_id TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('active','cancelled')),
        joined_at TEXT NOT NULL,
        cancelled_at TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(reservation_id,task_id)
    )""")
    conn.execute("""CREATE INDEX delivery_reservation_claim_active
        ON delivery_reservation_claim(reservation_id,state,joined_at,task_id)""")
    conn.execute("""CREATE TABLE delivery_reservation_callback (
        callback_id TEXT PRIMARY KEY,
        reservation_id TEXT NOT NULL REFERENCES delivery_reservation(id),
        transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
        outcome TEXT NOT NULL CHECK(outcome IN ('accepted','uncertain','completed','failed')),
        recorded_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE delivery_transfer_submit_guard (
        transfer_job_id TEXT PRIMARY KEY REFERENCES transfer_job(id),
        leader_reservation_id TEXT NOT NULL REFERENCES delivery_reservation(id),
        authorized_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE delivery_reservation_resolution (
        id TEXT PRIMARY KEY,
        reservation_id TEXT NOT NULL REFERENCES delivery_reservation(id),
        transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
        resolver TEXT NOT NULL,
        evidence_kind TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        failure_code TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK(outcome IN ('manual_review','resolved_no_effect')),
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX delivery_reservation_resolution_audit
        ON delivery_reservation_resolution(reservation_id,created_at,id)""")
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES (?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

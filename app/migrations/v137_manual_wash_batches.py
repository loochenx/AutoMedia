"""Append-only batch intent, one-use nonce, exact member reservation.

No changes to legacy rules, receipts, or queue interpretation.
"""

from app.contracts.episode_identity import utc_stamp
from app.migrations import execute_statements
from sqlite3 import Connection

VERSION = "v137_manual_wash_batches"


def apply(conn: Connection) -> None:
    execute_statements(
        conn,
        """
    CREATE TABLE wash_batch(
        id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL,
        binding_version INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('movie','tv')),
        tmdb_id INTEGER NOT NULL,
        scope TEXT NOT NULL CHECK(scope IN ('movie','season','series')),
        season INTEGER,
        goal TEXT NOT NULL,
        mode TEXT NOT NULL,
        nonce TEXT NOT NULL UNIQUE,
        intent_hash TEXT NOT NULL,
        frozen_json TEXT NOT NULL CHECK(json_valid(frozen_json)),
        max_additional_bytes INTEGER NOT NULL CHECK(max_additional_bytes>=0),
        additional_bytes INTEGER NOT NULL CHECK(additional_bytes>=0 AND additional_bytes<=max_additional_bytes),
        consent_at TEXT NOT NULL,
        deadline_at TEXT NOT NULL);
    CREATE INDEX wash_batch_history ON wash_batch(root_id,binding_version,kind,tmdb_id,consent_at);
    CREATE TABLE wash_group(
        id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES wash_batch(id),
        source_id TEXT NOT NULL,
        drive_id TEXT NOT NULL,
        share_hash TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('reuse','acquire')),
        frozen_json TEXT NOT NULL CHECK(json_valid(frozen_json)),
        transfer_id TEXT,
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
        UNIQUE(batch_id,source_id),
        UNIQUE(id,batch_id));
    CREATE UNIQUE INDEX wash_group_active_acquisition ON wash_group(drive_id,share_hash)
        WHERE active=1 AND action='acquire';
    CREATE TABLE wash_member(
        id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES wash_batch(id),
        group_id TEXT NOT NULL,
        episode_key TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        candidate_file_id TEXT,
        frozen_json TEXT NOT NULL CHECK(json_valid(frozen_json)),
        state TEXT NOT NULL CHECK(state IN ('queued','running','waiting','review','completed','failed','cancelled')),
        reason TEXT,
        legacy_item_id TEXT UNIQUE,
        receipt_id TEXT UNIQUE,
        updated_at TEXT NOT NULL,
        CHECK((state='completed')=(receipt_id IS NOT NULL)),
        CHECK(receipt_id IS NULL OR legacy_item_id IS NOT NULL),
        FOREIGN KEY(group_id,batch_id) REFERENCES wash_group(id,batch_id),
        UNIQUE(batch_id,episode_key),
        UNIQUE(batch_id,asset_id));
    CREATE UNIQUE INDEX wash_member_active_asset ON wash_member(asset_id)
        WHERE state IN ('queued','running','waiting','review');
    CREATE UNIQUE INDEX wash_member_active_candidate ON wash_member(candidate_file_id)
        WHERE candidate_file_id IS NOT NULL AND state IN ('queued','running','waiting','review');
    CREATE INDEX wash_member_queue ON wash_member(state,updated_at);
    CREATE TABLE wash_event(
        id INTEGER PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES wash_batch(id),
        member_id TEXT REFERENCES wash_member(id),
        event TEXT NOT NULL,
        detail_json TEXT NOT NULL CHECK(json_valid(detail_json)),
        created_at TEXT NOT NULL);
    CREATE INDEX wash_event_history ON wash_event(batch_id,id);
    CREATE TABLE wash_operation(
        id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES wash_batch(id),
        action TEXT NOT NULL CHECK(action IN ('confirm','cancel')),
        payload_hash TEXT NOT NULL,
        created_at TEXT NOT NULL);
    CREATE TRIGGER wash_batch_immutable BEFORE UPDATE ON wash_batch BEGIN
        SELECT RAISE(ABORT,'wash intent is immutable'); END;
    CREATE TRIGGER wash_group_immutable BEFORE UPDATE OF batch_id,source_id,drive_id,share_hash,action,frozen_json ON wash_group BEGIN
        SELECT RAISE(ABORT,'wash source is immutable'); END;
    CREATE TRIGGER wash_member_immutable BEFORE UPDATE OF batch_id,group_id,episode_key,asset_id,version_id,candidate_file_id,frozen_json ON wash_member BEGIN
        SELECT RAISE(ABORT,'wash member is immutable'); END;
    CREATE TRIGGER wash_group_transfer_immutable BEFORE UPDATE OF transfer_id ON wash_group
        WHEN OLD.transfer_id IS NOT NULL AND NEW.transfer_id IS NOT OLD.transfer_id BEGIN
        SELECT RAISE(ABORT,'wash transfer is immutable'); END;
    CREATE TRIGGER wash_member_receipt_immutable BEFORE UPDATE OF receipt_id,legacy_item_id ON wash_member
        WHEN (OLD.receipt_id IS NOT NULL AND NEW.receipt_id IS NOT OLD.receipt_id)
          OR (OLD.legacy_item_id IS NOT NULL AND NEW.legacy_item_id IS NOT OLD.legacy_item_id) BEGIN
        SELECT RAISE(ABORT,'wash receipt is immutable'); END;
    CREATE TRIGGER wash_member_completion_proof BEFORE UPDATE OF state,receipt_id ON wash_member
        WHEN NEW.state='completed' AND NOT EXISTS (
          SELECT 1 FROM upgrade_receipt u JOIN upgrade_item i ON i.id=u.item_id
          JOIN upgrade_run r ON r.id=i.run_id JOIN wash_batch b ON b.id=NEW.batch_id
          JOIN media_asset a ON a.id=NEW.asset_id
          WHERE u.id=NEW.receipt_id AND i.id=NEW.legacy_item_id AND i.state='completed'
            AND i.asset_id=NEW.asset_id AND u.old_version=NEW.version_id
            AND a.root_id=b.root_id AND r.root_id=b.root_id AND a.current_version_id=u.new_version
            AND (NEW.candidate_file_id IS NULL OR NEW.candidate_file_id=json_extract(u.evidence_json,'$.new.id'))
        ) BEGIN SELECT RAISE(ABORT,'wash completion requires exact receipt'); END;
    CREATE TRIGGER wash_event_immutable BEFORE UPDATE ON wash_event BEGIN
        SELECT RAISE(ABORT,'wash event is immutable'); END;
    CREATE TRIGGER wash_operation_immutable BEFORE UPDATE ON wash_operation BEGIN
        SELECT RAISE(ABORT,'wash operation is immutable'); END;
    """,
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

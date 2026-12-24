"""Fair group polling and non-replayable exact acquisition receipts (additive)."""

from app.contracts.episode_identity import utc_stamp
from app.migrations import execute_statements

VERSION = "v139_manual_wash_acquisition"


def apply(conn):
    execute_statements(
        conn,
        """
    ALTER TABLE wash_group ADD COLUMN lease_token TEXT;
    ALTER TABLE wash_group ADD COLUMN lease_until TEXT;
    ALTER TABLE wash_group ADD COLUMN next_at TEXT;
    ALTER TABLE wash_group ADD COLUMN observation_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE wash_group ADD COLUMN observed_receipt_id TEXT;
    CREATE TRIGGER wash_group_receipt_immutable BEFORE UPDATE OF observed_receipt_id ON wash_group
      WHEN OLD.observed_receipt_id IS NOT NULL AND NEW.observed_receipt_id IS NOT OLD.observed_receipt_id
      BEGIN SELECT RAISE(ABORT,'original provider receipt is immutable'); END;
    CREATE UNIQUE INDEX wash_dedicated_transfer ON wash_group(transfer_id) WHERE action='acquire';
    CREATE INDEX wash_acquisition_due ON wash_group(action,active,next_at);
    CREATE TABLE wash_source_check (
      operation_id TEXT PRIMARY KEY, command_hash TEXT NOT NULL, root_id TEXT NOT NULL, drive_id TEXT NOT NULL,
      source_id TEXT NOT NULL, started_at TEXT NOT NULL, next_allowed TEXT NOT NULL, result_json TEXT
    );
    CREATE INDEX wash_source_check_pacing ON wash_source_check(drive_id,next_allowed);
    CREATE TABLE wash_acquisition_evidence (
        member_id TEXT PRIMARY KEY REFERENCES wash_member(id),
        transfer_id TEXT NOT NULL REFERENCES transfer_job(id),
        cloud_file_id TEXT NOT NULL REFERENCES cloud_file(id),
        source_json TEXT NOT NULL CHECK(json_valid(source_json)),
        specs_json TEXT NOT NULL CHECK(json_valid(specs_json)),
        result TEXT NOT NULL CHECK(result IN ('matched','mismatch')),
        observed_at TEXT NOT NULL
    );
    CREATE TRIGGER wash_acquisition_evidence_immutable BEFORE UPDATE ON wash_acquisition_evidence
    BEGIN SELECT RAISE(ABORT,'acquisition receipt is immutable'); END;
    CREATE TRIGGER wash_acquisition_evidence_retained BEFORE DELETE ON wash_acquisition_evidence
    BEGIN SELECT RAISE(ABORT,'acquisition receipt is immutable'); END;
    """,
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

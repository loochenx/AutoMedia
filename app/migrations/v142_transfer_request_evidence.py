"""An allowlisted receipt per attempt, not a permission to issue a request."""
import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v142_transfer_request_evidence"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE transfer_request_evidence (
        transfer_id TEXT NOT NULL REFERENCES transfer_job(id) ON DELETE CASCADE,
        attempt_at TEXT NOT NULL, drive_id TEXT NOT NULL, source_hash TEXT NOT NULL,
        target_cid TEXT NOT NULL, kind TEXT NOT NULL, operation_sha256 TEXT NOT NULL,
        submission TEXT NOT NULL CHECK(submission IN('prepared','accepted','rejected','unknown')),
        receipt_state TEXT NOT NULL CHECK(receipt_state IN('unknown','processing','completed','failed')),
        reason TEXT NOT NULL CHECK(reason IN('prepared','response','duplicate','refused','unconfirmed','target_conflict')),
        provider_ref TEXT, observed_at TEXT NOT NULL, PRIMARY KEY(transfer_id,attempt_at)
    ) WITHOUT ROWID""")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

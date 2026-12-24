"""Immutable separate consent for an actual measured wash exception."""

from app.contracts.episode_identity import utc_stamp
from app.migrations import execute_statements

VERSION = "v140_manual_wash_followups"


def apply(conn):
    execute_statements(
        conn,
        """
        CREATE TABLE wash_review_operation(
            id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL REFERENCES wash_batch(id),
            member_id TEXT NOT NULL UNIQUE REFERENCES wash_member(id),
            choice TEXT NOT NULL CHECK(choice IN ('accept','keep')),
            payload_hash TEXT NOT NULL,
            decision_hash TEXT NOT NULL,
            evidence_hash TEXT NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TRIGGER wash_review_operation_immutable BEFORE UPDATE ON wash_review_operation
          BEGIN SELECT RAISE(ABORT,'wash review consent is immutable'); END;
        CREATE TRIGGER wash_review_operation_retained BEFORE DELETE ON wash_review_operation
          BEGIN SELECT RAISE(ABORT,'wash review consent is immutable'); END;
    """,
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

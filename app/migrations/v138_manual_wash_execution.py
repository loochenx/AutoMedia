"""Leases and durable execution evidence for exact per-member wash."""

from sqlite3 import Connection
from app.contracts.episode_identity import utc_stamp
from app.migrations import execute_statements

VERSION = "v138_manual_wash_execution"


def apply(conn: Connection) -> None:
    execute_statements(
        conn,
        """
    ALTER TABLE wash_member ADD COLUMN lease_token TEXT;
    ALTER TABLE wash_member ADD COLUMN lease_until TEXT;
    ALTER TABLE wash_member ADD COLUMN next_at TEXT;
    ALTER TABLE wash_member ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE wash_member ADD COLUMN execution_json TEXT CHECK(execution_json IS NULL OR json_valid(execution_json));
    ALTER TABLE wash_operation ADD COLUMN result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json));
    CREATE INDEX wash_member_leases ON wash_member(state,lease_until,next_at);
    CREATE TRIGGER wash_member_initial_queue BEFORE INSERT ON wash_member
        WHEN NEW.state!='queued' OR NEW.legacy_item_id IS NOT NULL OR NEW.receipt_id IS NOT NULL
        BEGIN SELECT RAISE(ABORT,'wash member must first be queued'); END;
    """,
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

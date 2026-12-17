"""Freeze external choices and measured track evidence separately from filename hints."""

from datetime import datetime, timezone
import sqlite3
from app.migrations import execute_statements

VERSION = "v126_upgrade_evidence"


def apply(conn: sqlite3.Connection) -> None:
    execute_statements(
        conn,
        """
        CREATE TABLE upgrade_source(
            item_id TEXT PRIMARY KEY REFERENCES upgrade_item(id),resource_id TEXT NOT NULL,
            digest TEXT NOT NULL,label TEXT NOT NULL,drive_id TEXT NOT NULL,scope TEXT NOT NULL,
            automatic INTEGER NOT NULL CHECK(automatic IN (0,1)),authorized_at TEXT);
        CREATE INDEX upgrade_daily ON upgrade_source(automatic,authorized_at,scope);
        CREATE INDEX upgrade_batch ON upgrade_item(transfer_id,state);
        CREATE TABLE media_spec_evidence(
            id INTEGER PRIMARY KEY,file_id TEXT NOT NULL REFERENCES cloud_file(id),size INTEGER NOT NULL,
            pickcode TEXT NOT NULL,source TEXT NOT NULL,spec_json TEXT NOT NULL,observed_at TEXT NOT NULL);
        CREATE INDEX measured_specs ON media_spec_evidence(file_id,id);
    """,
    )
    conn.execute(
        "INSERT INTO schema_migration VALUES(?,?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

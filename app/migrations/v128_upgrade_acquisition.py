"""Store independent acquisition authorization without creating a subscription."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v128_upgrade_acquisition"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE upgrade_acquisition (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES upgrade_item(id),
            transfer_id TEXT NOT NULL UNIQUE REFERENCES transfer_job(id),
            drive_id TEXT NOT NULL,
            share_hash TEXT NOT NULL,
            scope_json TEXT NOT NULL CHECK(json_valid(scope_json)),
            state TEXT NOT NULL CHECK(state IN (
                'authorized','observe_only','candidate','blocked','cancelled'
            )),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            next_check_at TEXT
        )"""
    )
    conn.execute(
        """CREATE UNIQUE INDEX idx_upgrade_acquisition_pending
           ON upgrade_acquisition(drive_id, share_hash)
           WHERE state IN ('authorized','observe_only')"""
    )
    conn.execute(
        """CREATE UNIQUE INDEX idx_upgrade_acquisition_item_pending
           ON upgrade_acquisition(item_id) WHERE state IN ('authorized','observe_only')"""
    )
    conn.execute(
        """CREATE TABLE upgrade_acquisition_preview (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES upgrade_item(id) ON DELETE CASCADE,
            scope_json TEXT NOT NULL CHECK(json_valid(scope_json)),
            expires_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX idx_upgrade_acquisition_preview_expiry ON upgrade_acquisition_preview(expires_at)"
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

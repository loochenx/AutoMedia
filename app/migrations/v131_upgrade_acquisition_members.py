"""Associate a single exact acquisition and its receipts with multiple wash items."""

import sqlite3
from app.contracts.episode_identity import utc_stamp


VERSION = "v131_upgrade_acquisition_members"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE upgrade_acquisition_member (
            acquisition_id TEXT NOT NULL REFERENCES upgrade_acquisition(id) ON DELETE CASCADE,
            item_id TEXT NOT NULL REFERENCES upgrade_item(id),
            share_fid TEXT NOT NULL,
            cloud_file_id TEXT REFERENCES cloud_file(id),
            outcome TEXT NOT NULL CHECK(outcome IN ('waiting','candidate','review')),
            PRIMARY KEY(acquisition_id,item_id),
            UNIQUE(acquisition_id,share_fid)
        )"""
    )
    conn.execute(
        "CREATE INDEX idx_upgrade_acquisition_member_item ON upgrade_acquisition_member(item_id)"
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

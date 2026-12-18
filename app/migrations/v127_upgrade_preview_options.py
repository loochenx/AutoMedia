"""Freeze manual upgrade options and the exact project assets they compare."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v127_upgrade_preview_options"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE upgrade_preview_option (
            item_id TEXT NOT NULL REFERENCES upgrade_item(id) ON DELETE CASCADE,
            file_id TEXT NOT NULL REFERENCES cloud_file(id),
            rank INTEGER NOT NULL,
            current_json TEXT NOT NULL CHECK(json_valid(current_json)),
            candidate_json TEXT NOT NULL CHECK(json_valid(candidate_json)),
            PRIMARY KEY(item_id,file_id),
            UNIQUE(item_id,rank)
        )"""
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

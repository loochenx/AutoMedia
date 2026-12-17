"""Append immutable inspected tracks, bound to an exact cloud file observation."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v129_media_specs_evidence"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE media_specs_evidence (
            file_id TEXT NOT NULL REFERENCES cloud_file(id),
            fingerprint TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            method TEXT NOT NULL,
            tracks_json TEXT NOT NULL CHECK(json_valid(tracks_json)),
            observed_at TEXT NOT NULL,
            PRIMARY KEY(file_id,fingerprint,method,payload_sha256)
        )"""
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

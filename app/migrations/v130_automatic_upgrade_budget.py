"""Durable budget for future automatic upgrade fetch intents, independent of manual work."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v130_automatic_upgrade_budget"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE automatic_upgrade_budget (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES upgrade_item(id),
            rule_id TEXT NOT NULL REFERENCES upgrade_rule(id),
            rule_version INTEGER NOT NULL,
            asset_version_id TEXT NOT NULL REFERENCES asset_version(id),
            work_key TEXT NOT NULL,
            source_sha256 TEXT NOT NULL,
            reserved_at TEXT NOT NULL,
            UNIQUE(rule_id,rule_version,asset_version_id,source_sha256)
        )"""
    )
    conn.execute(
        "CREATE INDEX idx_automatic_upgrade_budget_window ON automatic_upgrade_budget(reserved_at,work_key)"
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

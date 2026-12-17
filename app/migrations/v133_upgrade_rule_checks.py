"""Add exact receipts for explicit rule checks, without rewriting previous runs."""
import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v133_upgrade_rule_checks"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE upgrade_rule_check(
        id TEXT PRIMARY KEY,rule_id TEXT NOT NULL REFERENCES upgrade_rule(id),rule_version INTEGER NOT NULL,
        run_id TEXT REFERENCES upgrade_run(id),execution_run_id TEXT REFERENCES upgrade_run(id),
        requested_at TEXT NOT NULL,checked_at TEXT)""")
    conn.execute("CREATE INDEX pending_rule_check ON upgrade_rule_check(rule_id,rule_version) WHERE checked_at IS NULL")
    conn.execute("CREATE INDEX upgrade_history_page ON upgrade_run(root_id,created_at DESC,id DESC)")
    conn.execute("CREATE INDEX upgrade_rule_history ON upgrade_run(root_id,rule_id,created_at DESC,id DESC)")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

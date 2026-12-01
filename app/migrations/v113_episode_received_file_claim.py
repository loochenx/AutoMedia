"""Bound source-file identity checks by provider file reference."""
import sqlite3
from app.contracts.episode_identity import utc_stamp

VERSION='v113_episode_received_file_claim'
LEGACY_VERSION = "v106_episode_received_file_claim"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE INDEX episode_task_file_reference ON episode_task_file_evidence(file_id,episode_id,observation_id)')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,utc_stamp()))

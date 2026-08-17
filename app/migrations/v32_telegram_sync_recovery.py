"""Persist Telegram retry state and resumable recent-index watermarks."""

import sqlite3
from datetime import datetime, timedelta, timezone


VERSION = "v32_telegram_sync_recovery"


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row["name"] if isinstance(row, sqlite3.Row) else row[1])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def apply(conn: sqlite3.Connection) -> None:
    current = datetime.now(timezone.utc)
    now = current.isoformat()
    retry_at = (current + timedelta(minutes=15)).isoformat()
    channel_columns = _columns(conn, "telegram_channel")
    channel_additions = {
        "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
        "next_retry_at": "DATETIME",
        "last_attempt_at": "DATETIME",
        "last_success_at": "DATETIME",
        "last_failure_code": "TEXT",
    }
    recent_columns = _columns(conn, "telegram_recent_index_channel")
    sync_job_columns = _columns(conn, "telegram_sync_job")

    with conn:
        for name, declaration in channel_additions.items():
            if name not in channel_columns:
                conn.execute(
                    f"ALTER TABLE telegram_channel ADD COLUMN {name} {declaration}"
                )
        if "newest_message_id" not in recent_columns:
            conn.execute(
                """ALTER TABLE telegram_recent_index_channel
                   ADD COLUMN newest_message_id INTEGER NOT NULL DEFAULT 0"""
            )
        if "failure_code" not in sync_job_columns:
            conn.execute(
                "ALTER TABLE telegram_sync_job ADD COLUMN failure_code TEXT"
            )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_telegram_channel_retry
               ON telegram_channel(enabled, access_state, next_retry_at, last_synced_at)"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_resource_origin_published
               ON resource_origin(resource_id, published_at DESC)"""
        )
        # Older builds used a generic terminal state for every unclassified
        # exception. Those channels are safe to retry; explicit access errors
        # use their own stable error codes and remain terminal.
        conn.execute(
            """UPDATE telegram_channel
                  SET access_state = 'retrying', next_retry_at = ?,
                      consecutive_failures = CASE
                          WHEN consecutive_failures < 1 THEN 1
                          ELSE consecutive_failures END,
                      last_failure_code = COALESCE(last_failure_code, last_error_code),
                      updated_at = ?
                WHERE enabled = 1 AND access_state = 'error'
                  AND COALESCE(last_error_code, '') IN ('sync_failed', 'sync_retrying')""",
            (retry_at, now),
        )
        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (VERSION, now),
        )

"""Independent Telegram search checkpoints shared by subscriptions."""
import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v120_telegram_history"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE telegram_history (
            query_key TEXT NOT NULL,
            channel_id TEXT NOT NULL REFERENCES telegram_channel(id) ON DELETE CASCADE,
            cursor_id INTEGER NOT NULL,
            covered_days INTEGER NOT NULL CHECK (covered_days IN (0, 90, 365, -1)),
            started_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            failures INTEGER NOT NULL,
            retry_at TEXT,
            error_code TEXT,
            PRIMARY KEY (query_key, channel_id)
        ) WITHOUT ROWID
    """)
    conn.execute("CREATE INDEX telegram_history_channel ON telegram_history(channel_id)")
    conn.execute("INSERT INTO schema_migration VALUES (?,?)", (VERSION, utc_stamp()))

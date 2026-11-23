"""Record pending Telegram POSTs and the bot-wide retry deadline."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v101_ingest_notice_attempt"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE pipeline_task ADD COLUMN notice_attempted_at TEXT")
    conn.execute("""CREATE TABLE telegram_notice_backoff (
        id INTEGER PRIMARY KEY CHECK (id = 1), retry_at TEXT NOT NULL
    )""")
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)", (VERSION, datetime.now(timezone.utc).isoformat()))

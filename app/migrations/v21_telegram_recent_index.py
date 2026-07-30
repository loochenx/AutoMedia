"""Resumable, bounded Telegram indexing for recent 115 share resources."""

import json
import sqlite3
import uuid
from datetime import datetime


VERSION = "v21_telegram_recent_index"


def apply(conn: sqlite3.Connection) -> None:
    """Add resumable recent-index state without changing historical resources."""
    with conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS telegram_recent_index_channel (
                id TEXT PRIMARY KEY,
                parent_job_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                since_at DATETIME NOT NULL,
                cursor_max_id INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'pending',
                processed_count INTEGER NOT NULL DEFAULT 0,
                resource_count INTEGER NOT NULL DEFAULT 0,
                unique_resource_count INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0,
                oldest_message_at DATETIME,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_run_at DATETIME,
                last_error_code TEXT,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                completed_at DATETIME,
                UNIQUE(parent_job_id, channel_id),
                FOREIGN KEY(channel_id) REFERENCES telegram_channel(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_tg_recent_index_pending
                ON telegram_recent_index_channel(parent_job_id, state, next_run_at, channel_id);

            CREATE TABLE IF NOT EXISTS telegram_resource_occurrence (
                id TEXT PRIMARY KEY,
                resource_id TEXT NOT NULL,
                origin_id TEXT NOT NULL,
                telegram_message_id TEXT,
                channel_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                share_hash TEXT NOT NULL,
                source_url TEXT,
                published_at DATETIME,
                deleted BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                UNIQUE(channel_id, message_id, share_hash),
                FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE,
                FOREIGN KEY(origin_id) REFERENCES resource_origin(id) ON DELETE CASCADE,
                FOREIGN KEY(telegram_message_id) REFERENCES telegram_message(id) ON DELETE SET NULL,
                FOREIGN KEY(channel_id) REFERENCES telegram_channel(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_tg_occurrence_origin
                ON telegram_resource_occurrence(origin_id, deleted, published_at DESC);
            CREATE INDEX IF NOT EXISTS idx_tg_occurrence_message
                ON telegram_resource_occurrence(telegram_message_id, deleted);
        """)

        # Preserve the relationship for any already indexed Telegram origins.
        # Their old source key was message-scoped, while new imports aggregate
        # the visible origin by channel and retain individual occurrences here.
        rows = conn.execute("""
            SELECT origin.id AS origin_id, origin.resource_id, origin.metadata_json,
                   origin.source_url, origin.published_at, item.share_hash
            FROM resource_origin AS origin
            JOIN resource_item AS item ON item.id = origin.resource_id
            WHERE origin.provider = 'telegram'
        """).fetchall()
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            message_row_id = str(metadata.get("telegramMessageId") or "")
            if not message_row_id:
                continue
            message = conn.execute(
                "SELECT channel_id, message_id FROM telegram_message WHERE id = ?",
                (message_row_id,),
            ).fetchone()
            if not message:
                continue
            conn.execute("""
                INSERT OR IGNORE INTO telegram_resource_occurrence
                   (id, resource_id, origin_id, telegram_message_id, channel_id,
                    message_id, share_hash, source_url, published_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                str(uuid.uuid4()), row["resource_id"], row["origin_id"], message_row_id,
                message["channel_id"], message["message_id"], row["share_hash"],
                row["source_url"], row["published_at"],
                datetime.now().isoformat(), datetime.now().isoformat(),
            ))

        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (VERSION, datetime.now().isoformat()),
        )

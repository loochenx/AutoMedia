"""Collapse Telegram source cards left by pre-v29 host-specific hashes."""

import logging
import sqlite3

from app.migrations.v29_115_share_aliases import _dedupe_telegram_origins


logger = logging.getLogger("db.migration.v30")
VERSION = "v30_telegram_origin_aliases"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    with conn:
        removed = _dedupe_telegram_origins(conn)
        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, datetime('now'))",
            (VERSION,),
        )
    logger.info("Collapsed %d repeated Telegram source cards", removed)

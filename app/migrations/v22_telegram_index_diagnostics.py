"""Per-channel, privacy-preserving diagnostics for Telegram recent indexing."""

import sqlite3
from datetime import datetime


VERSION = "v22_telegram_index_diagnostics"


def apply(conn: sqlite3.Connection) -> None:
    with conn:
        for name in (
            "body_link_count",
            "entity_link_count",
            "button_link_count",
            "unresolved_115_count",
        ):
            try:
                conn.execute(
                    f"ALTER TABLE telegram_recent_index_channel "
                    f"ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (VERSION, datetime.now().isoformat()),
        )

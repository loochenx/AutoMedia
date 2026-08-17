"""Persist the type of 115 operation used by a resource."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v38_offline_transfer_type"


def _add_column(conn: sqlite3.Connection, statement: str) -> None:
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    _add_column(conn, "ALTER TABLE resource_item ADD COLUMN transfer_type TEXT NOT NULL DEFAULT 'share'")
    _add_column(conn, "ALTER TABLE resource_origin ADD COLUMN transfer_type TEXT NOT NULL DEFAULT 'share'")
    _add_column(conn, "ALTER TABLE resource_candidate ADD COLUMN transfer_type TEXT NOT NULL DEFAULT 'share'")
    conn.execute("UPDATE resource_item SET transfer_type = 'share' WHERE transfer_type IS NULL OR transfer_type = ''")
    conn.execute("UPDATE resource_origin SET transfer_type = 'share' WHERE transfer_type IS NULL OR transfer_type = ''")
    conn.execute("UPDATE resource_candidate SET transfer_type = 'share' WHERE transfer_type IS NULL OR transfer_type = ''")
    # Existing rows are all 115 share resources.  Keep this explicit so a
    # future migration cannot accidentally infer a download mode from a
    # legacy title or event text.
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

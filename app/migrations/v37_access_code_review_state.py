"""Track whether a Telegram 115 access code was safely verified."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v37_access_code_review_state"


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
    _add_column(
        conn,
        "ALTER TABLE resource_origin ADD COLUMN access_code_state TEXT NOT NULL DEFAULT 'missing'",
    )
    conn.execute(
        """UPDATE resource_origin
              SET access_code_state = CASE
                WHEN NULLIF(TRIM(COALESCE(access_code, '')), '') IS NULL
                  THEN 'missing'
                ELSE 'configured'
              END
            WHERE access_code_state IS NULL OR access_code_state = 'missing'""",
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

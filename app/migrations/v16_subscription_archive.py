import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v16")
VERSION = "v16_subscription_archive"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    try:
        conn.execute("ALTER TABLE subscription ADD COLUMN archived_at DATETIME")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
    now = datetime.now().isoformat()
    # Old builds prevented duplicates in the API, but archive any unexpected
    # older duplicates instead of failing the entire upgrade.
    conn.execute(
        """WITH ranked AS (
             SELECT id,
                    ROW_NUMBER() OVER (
                      PARTITION BY tmdb_id, kind, COALESCE(season, -1)
                      ORDER BY created_at DESC, id
                    ) AS position
               FROM subscription WHERE archived_at IS NULL
           )
           UPDATE subscription
              SET enabled = 0, archived_at = ?
            WHERE id IN (SELECT id FROM ranked WHERE position > 1)""",
        (now,),
    )
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_subscription_active
            ON subscription(archived_at, enabled, created_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_subscription_identity_active
            ON subscription(tmdb_id, kind, COALESCE(season, -1))
            WHERE archived_at IS NULL;
    """)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

"""Add optional subscription ranking preferences without altering existing choices."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v123_subscription_source_preference"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""ALTER TABLE subscription ADD COLUMN preferred_source TEXT
        CHECK (preferred_source IS NULL OR preferred_source IN ('pansou','rss','telegram','torznab'))""")
    conn.execute("""ALTER TABLE resource_candidate ADD COLUMN source_preferred INTEGER NOT NULL DEFAULT 0
        CHECK (source_preferred IN (0,1))""")
    conn.execute("INSERT INTO schema_migration(version,applied_at) VALUES(?,?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

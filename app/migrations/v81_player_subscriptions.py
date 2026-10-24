"""Opt-in player access, stable IDs and protected subscription ownership."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v81_player_subscriptions"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("""CREATE TABLE player_subscription_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        allow_remove INTEGER NOT NULL DEFAULT 0 CHECK(allow_remove IN (0,1)),
        credential_tag TEXT
    )""")
    conn.execute("INSERT INTO player_subscription_settings(id) VALUES(1)")
    conn.execute("""CREATE TABLE player_session (
        token_sha256 TEXT PRIMARY KEY, credential_tag TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        revoked_at INTEGER
    )""")
    conn.execute("""CREATE TABLE subscription_source (
        subscription_id TEXT NOT NULL REFERENCES subscription(id),
        source TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(subscription_id,source)
    )""")
    conn.execute("""INSERT INTO subscription_source
        SELECT id,'legacy',1,?,? FROM subscription""", (now, now))
    conn.execute("""CREATE TABLE player_subscription_id (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        subscription_id TEXT NOT NULL UNIQUE REFERENCES subscription(id),
        year TEXT, created_at TEXT NOT NULL
    )""")
    conn.execute("INSERT INTO schema_migration(version,applied_at) VALUES(?,?)", (VERSION, now))

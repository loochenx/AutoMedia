"""No historical identity inference. Original submission and later inquiry stay separate."""

import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v143_transfer_observations"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE transfer_request_evidence ADD COLUMN account_key TEXT")
    conn.execute("""CREATE TABLE transfer_observation (
        operation_id TEXT PRIMARY KEY, scope_key TEXT NOT NULL,
        task_id TEXT NOT NULL, account_key TEXT NOT NULL, started REAL NOT NULL,
        outcome TEXT NOT NULL CHECK(outcome IN ('checking','processing','completed','failed','unconfirmed','protected','unavailable','changed')),
        finished REAL, dispatched INTEGER NOT NULL DEFAULT 0 CHECK(dispatched IN (0,1))
    )""")
    conn.execute(
        "CREATE TABLE transfer_observation_hold(account_key TEXT PRIMARY KEY,until_time REAL NOT NULL)"
    )
    conn.execute("CREATE INDEX transfer_obs_scope ON transfer_observation(scope_key,started DESC)")
    conn.execute(
        "CREATE INDEX transfer_obs_account ON transfer_observation(account_key,started DESC)"
    )
    conn.execute(
        "CREATE INDEX transfer_original_provider_ref ON transfer_request_evidence(provider_ref) WHERE provider_ref IS NOT NULL"
    )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))

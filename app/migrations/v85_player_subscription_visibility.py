"""Expose existing subscriptions with stable Rex IDs and explicit cancel intent."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v85_player_subscription_visibility"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE subscription ADD COLUMN player_cancelled_at TEXT")
    # Preserve previously issued IDs. Mapping a subscription is not a new
    # subscription source and never schedules reconciliation or provider work.
    conn.execute("""INSERT INTO player_subscription_id(subscription_id,year,created_at)
        SELECT sub.id,NULL,? FROM subscription sub
        WHERE NOT EXISTS (SELECT 1 FROM player_subscription_id external WHERE external.subscription_id=sub.id)
        ORDER BY sub.created_at,sub.id""", (datetime.now(timezone.utc).isoformat(),))
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

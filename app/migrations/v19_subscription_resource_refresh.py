"""Conditionally refresh missing-subscription resources without a startup fan-out."""

import logging
import sqlite3
from datetime import datetime, timedelta


logger = logging.getLogger("db.migration.v19")
VERSION = "v19_subscription_resource_refresh"
RESOURCE_REFRESH_CRON = "15 */12 * * *"


def apply(conn: sqlite3.Connection) -> None:
    """Add durable state for the conservative PanSou refresh scheduler.

    The schedule is deliberately initialized at its *next* cron occurrence.
    Upgrading an existing installation must never immediately fan out into a
    query for every historical subscription.
    """

    logger.info("Applying migration %s...", VERSION)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS subscription_resource_refresh (
            subscription_id TEXT PRIMARY KEY,
            last_evaluated_at DATETIME,
            last_started_at DATETIME,
            last_completed_at DATETIME,
            last_result TEXT,
            last_skip_reason TEXT,
            next_eligible_at DATETIME,
            last_job_id TEXT,
            last_error_code TEXT,
            updated_at DATETIME NOT NULL,
            FOREIGN KEY(subscription_id) REFERENCES subscription(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_subscription_resource_refresh_due
            ON subscription_resource_refresh(next_eligible_at, subscription_id);
        CREATE INDEX IF NOT EXISTS idx_subscription_refresh_active
            ON subscription(archived_at, enabled, id);
        """
    )
    now = datetime.now().astimezone()
    # Keep this migration independently runnable: the application validates
    # and evaluates Cron expressions, while this one-time bootstrap needs only
    # the known default of 00:15 / 12:15.
    candidates = [
        now.replace(hour=0, minute=15, second=0, microsecond=0),
        now.replace(hour=12, minute=15, second=0, microsecond=0),
        (now + timedelta(days=1)).replace(hour=0, minute=15, second=0, microsecond=0),
    ]
    next_run = min(item for item in candidates if item > now).isoformat()
    conn.execute(
        """INSERT OR IGNORE INTO automation_schedule
           (id, cron, enabled, next_run_at, updated_at)
           VALUES (?, ?, 1, ?, ?)""",
        ("resource.refresh", RESOURCE_REFRESH_CRON, next_run, now.isoformat()),
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now.isoformat()),
    )

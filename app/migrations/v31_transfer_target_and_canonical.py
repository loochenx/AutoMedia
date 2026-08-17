"""Make transfer dedupe target-aware and normalize legacy 115 hosts."""

import sqlite3
from datetime import datetime, timezone

from app.domain import canonical_share_url, resource_url_hash, resource_share_hash

VERSION = "v31_transfer_target_and_canonical"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # The old index allowed only one active transfer for a share/account even
    # after the user deliberately changed the destination directory.
    conn.execute("DROP INDEX IF EXISTS idx_transfer_active_url")
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_transfer_active_target
           ON transfer_job(COALESCE(share_hash, url_hash), drive_id, target_dir)
           WHERE state NOT IN ('completed', 'failed', 'cancelled')"""
    )

    for table, url_column, hash_column, url_hash_column in (
        ("resource_item", "share_url", "share_hash", None),
        ("resource_candidate", "url", "share_hash", "url_hash"),
        ("transfer_job", "url", "share_hash", "url_hash"),
    ):
        rows = conn.execute(
            f"SELECT id, {url_column} AS url FROM {table} WHERE {url_column} IS NOT NULL"
        ).fetchall()
        for row in rows:
            normalized = canonical_share_url(str(row["url"] or ""))
            if not normalized:
                continue
            if url_hash_column:
                conn.execute(
                    f"UPDATE {table} SET {url_column} = ?, {url_hash_column} = ?, {hash_column} = ? WHERE id = ?",
                    (normalized, resource_url_hash(normalized), resource_share_hash(normalized), row["id"]),
                )
            else:
                conn.execute(
                    f"UPDATE {table} SET {url_column} = ?, {hash_column} = ? WHERE id = ?",
                    (normalized, resource_share_hash(normalized), row["id"]),
                )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

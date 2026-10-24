"""Index historical evidence references used by bounded scan cleanup."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v89_asset_scan_evidence_retention"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX asset_version_scan_path "
        "ON asset_version(scan_id, json_extract(observation_json, '$.path'))"
    )
    conn.execute(
        "CREATE INDEX media_asset_first_seen_path "
        "ON media_asset(first_seen_scan_id, path)"
    )
    conn.execute(
        "CREATE INDEX media_asset_last_seen_path "
        "ON media_asset(last_seen_scan_id, path)"
    )
    conn.execute(
        "CREATE INDEX local_adoption_scan_path "
        "ON local_adoption_receipt(scan_id, path)"
    )
    conn.execute(
        "INSERT INTO schema_migration VALUES (?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

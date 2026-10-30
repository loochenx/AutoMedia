"""Index immutable version evidence without rewriting observations or receipts."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v94_inventory_quarantine_index"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE INDEX asset_version_quarantine ON asset_version(id)
        WHERE CASE WHEN json_valid(observation_json) THEN
            (json_extract(observation_json, '$.status') != 'verified'
             OR json_extract(observation_json, '$.identity') IS NULL)
            ELSE 1 END""")
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))

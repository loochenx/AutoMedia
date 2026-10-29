"""Index the receipt lookup shared by batched task presentation projections."""

from datetime import datetime, timezone
import sqlite3

VERSION = 'v92_presentation_receipt_index'


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE INDEX presentation_observation_by_receipt ON presentation_observation(source_receipt_id)')
    conn.execute('INSERT INTO schema_migration VALUES (?,?)', (VERSION, datetime.now(timezone.utc).isoformat()))

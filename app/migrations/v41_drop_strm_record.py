"""Drop the never-used strm_record table.

Nothing has ever written to it: the .strm files themselves and
``pipeline_task.local_strm_path`` are the only record of what was generated.
Production has zero rows, so there is no data to preserve.
"""

import sqlite3
from datetime import datetime, timezone

VERSION = "v41_drop_strm_record"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    conn.execute("DROP TABLE IF EXISTS strm_record")
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )

"""Cover the exact existing clearable-history predicate without rewriting facts."""
import sqlite3
from datetime import datetime, timezone

VERSION = "v96_terminal_task_count_index"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE INDEX pipeline_terminal_clearable ON pipeline_task
        (state,COALESCE(completed_at,updated_at))
        WHERE state IN ('adopted','cancelled','completed')""")
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',
                 (VERSION,datetime.now(timezone.utc).isoformat()))

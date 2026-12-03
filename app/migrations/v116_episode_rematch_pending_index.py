"""Look up pending episode rematches for one subscription during task creation."""
import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = "v116_episode_rematch_pending_index"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE INDEX episode_rematch_pending_subscription
                    ON episode_mapping_rematch(subscription_id, task_id) WHERE state='pending'""")
    conn.execute("INSERT INTO schema_migration VALUES (?,?)", (VERSION, utc_stamp()))

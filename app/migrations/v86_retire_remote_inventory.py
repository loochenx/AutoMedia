"""Retire remote inventory after all unfinished tasks use asset delivery.

Historical task policies, events and receipt facts are never relabelled.
"""

import sqlite3
from datetime import datetime, timezone

VERSION = "v86_retire_remote_inventory"

RETIRED_TABLES = ("emby_episode_snapshot", "emby_media_snapshot", "media_library_mapping", "media_server_instance")


def apply(conn: sqlite3.Connection) -> None:
    if conn.execute("""SELECT 1 FROM pipeline_task
        WHERE completion_policy != 'asset_delivery_v1'
        AND state NOT IN ('completed','adopted','cancelled') LIMIT 1""").fetchone():
        raise RuntimeError("仍有未完成的历史任务，无法移除旧库存体系")
    conn.execute("""UPDATE pipeline_task SET state='pending_delivery'
        WHERE completion_policy='asset_delivery_v1' AND state IN ('pending_emby','awaiting_emby')""")
    conn.execute("""UPDATE pipeline_task SET resume_state='pending_delivery'
        WHERE completion_policy='asset_delivery_v1' AND resume_state IN ('pending_emby','awaiting_emby')""")
    conn.execute("DELETE FROM automation_schedule WHERE id='emby.sync'")
    for table in RETIRED_TABLES:
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, datetime.now(timezone.utc).isoformat()))

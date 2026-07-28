import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v17")
VERSION = "v17_read_model_indexes"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_job_run_module_state_updated
            ON job_run(module, state, updated_at DESC, id);
        CREATE INDEX IF NOT EXISTS idx_pipeline_task_state_updated
            ON pipeline_task(state, updated_at DESC, id);
        CREATE INDEX IF NOT EXISTS idx_resource_item_seen_cursor
            ON resource_item(last_seen_at DESC, id);
        CREATE INDEX IF NOT EXISTS idx_resource_origin_item_status
            ON resource_origin(resource_id, enabled, stale_at, provider);
        CREATE INDEX IF NOT EXISTS idx_resource_health_state_expiry
            ON resource_link_health(state, expires_at, url_hash);
        CREATE INDEX IF NOT EXISTS idx_emby_snapshot_library_kind
            ON emby_media_snapshot(library_id, kind, synced_at DESC);
    """)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now().isoformat()),
    )

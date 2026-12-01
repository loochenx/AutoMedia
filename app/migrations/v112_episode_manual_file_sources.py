"""Retain actual share observations and scope hand-picked sources to demand."""
import sqlite3
from app.contracts.episode_identity import utc_stamp

VERSION='v112_episode_manual_file_sources'
LEGACY_VERSION = "v105_episode_manual_file_sources"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_manual_pack_scan(
        job_id TEXT PRIMARY KEY REFERENCES job_run(id) ON DELETE CASCADE,subscription_id TEXT NOT NULL REFERENCES subscription(id),
        series_id TEXT NOT NULL REFERENCES episode_series(id),drive_id TEXT NOT NULL,
        share_hash TEXT NOT NULL,files_json TEXT NOT NULL CHECK(json_valid(files_json)),files_sha256 TEXT NOT NULL,
        complete INTEGER NOT NULL CHECK(complete IN(0,1)),created_at TEXT NOT NULL)''')
    conn.execute('CREATE INDEX episode_manual_pack_lookup ON episode_manual_pack_scan(subscription_id,share_hash,created_at DESC,job_id)')
    conn.execute('''CREATE TABLE episode_manual_source_scope(
        origin_id TEXT PRIMARY KEY REFERENCES resource_origin(id),task_id TEXT NOT NULL REFERENCES pipeline_task(id),
        scan_job_id TEXT REFERENCES episode_manual_pack_scan(job_id),original_file_id TEXT,created_at TEXT NOT NULL,
        CHECK((scan_job_id IS NOT NULL AND original_file_id IS NOT NULL) OR (scan_job_id IS NULL AND original_file_id IS NULL)))''')
    conn.execute('CREATE INDEX episode_manual_source_scan ON episode_manual_source_scope(scan_job_id) WHERE scan_job_id IS NOT NULL')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,utc_stamp()))

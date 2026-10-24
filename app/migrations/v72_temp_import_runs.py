"""Persist the full manual Temp import without a giant job metadata blob."""

import sqlite3
from datetime import datetime, timezone


VERSION = "v72_temp_import_runs"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS temp_import_directory (
            run_id TEXT NOT NULL,
            path TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            is_collection INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(run_id, path),
            FOREIGN KEY(run_id) REFERENCES job_run(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_temp_import_directory_pending
            ON temp_import_directory(run_id, state, path)""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS temp_import_group (
            run_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            folder TEXT NOT NULL,
            query TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'discovered',
            reason TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            candidates_json TEXT NOT NULL DEFAULT '[]',
            file_count INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(run_id, group_id),
            FOREIGN KEY(run_id) REFERENCES job_run(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_temp_import_group_status
            ON temp_import_group(run_id, status, folder)""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS temp_import_file (
            run_id TEXT NOT NULL,
            file_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            source_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'discovered',
            plan_json TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            result_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(run_id, file_id),
            FOREIGN KEY(run_id, group_id)
                REFERENCES temp_import_group(run_id, group_id) ON DELETE CASCADE
        )
    """)
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_temp_import_file_group
            ON temp_import_file(run_id, group_id)""")
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )

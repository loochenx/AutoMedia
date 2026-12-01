"""Preserve the actual request and provenance of each consumed V2 permit."""

import sqlite3

from app.contracts.episode_identity import utc_stamp


VERSION = 'v114_episode_transfer_submission'
LEGACY_VERSION = "v107_episode_transfer_submission"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE episode_transfer_submission (
        transfer_job_id TEXT PRIMARY KEY REFERENCES delivery_transfer_submit_guard(transfer_job_id),
        task_id TEXT NOT NULL REFERENCES pipeline_task(id),
        resource_id TEXT NOT NULL REFERENCES resource_item(id),
        drive_id TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        whole_pack INTEGER NOT NULL CHECK(whole_pack IN(0,1)),
        request_sha256 TEXT NOT NULL,
        proof_json TEXT NOT NULL CHECK(json_valid(proof_json)),
        proof_sha256 TEXT NOT NULL,
        no_effect_at TEXT
    )''')
    conn.execute('''CREATE INDEX episode_live_acquisition ON episode_transfer_submission(drive_id,source_sha256)
        WHERE no_effect_at IS NULL''')
    conn.execute('''CREATE TABLE episode_transfer_selection (
        transfer_job_id TEXT NOT NULL REFERENCES episode_transfer_submission(transfer_job_id),
        file_id TEXT NOT NULL,
        PRIMARY KEY(transfer_job_id,file_id)
    ) WITHOUT ROWID''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)', (VERSION, utc_stamp()))

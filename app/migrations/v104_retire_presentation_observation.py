"""Settle outstanding playback-presentation jobs and retain their history."""

import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

VERSION = "v104_retire_presentation_observation"


def apply(conn: sqlite3.Connection) -> None:
    stamp = datetime.now(timezone.utc).isoformat()
    jobs = conn.execute(
        """SELECT id, state, progress_current, progress_total FROM job_run
           WHERE kind='presentation_observe'
             AND state IN ('queued','running','waiting_user','waiting_resource','waiting_retry')"""
    ).fetchall()
    for job_id, state, current, total in jobs:
        conn.execute(
            """UPDATE job_run SET state='cancelled', stage='cancelled', cancel_requested=0,
               next_run_at=NULL, lease_until=NULL, completed_at=?, updated_at=?,
               failure_code=NULL, failure_detail=NULL WHERE id=?""",
            (stamp, stamp, job_id),
        )
        conn.execute(
            """INSERT INTO job_event
               (id,job_id,stage,from_state,to_state,detail,progress_current,progress_total,created_at)
               VALUES (?,?,'cancelled',?,'cancelled',?,?,?,?)""",
            (str(uuid4()), job_id, state, "展示识别功能已停用", current, total, stamp),
        )
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, stamp))

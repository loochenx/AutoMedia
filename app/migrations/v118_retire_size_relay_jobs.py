"""Archive the retired size-maintenance jobs without touching their evidence."""

from datetime import datetime, timezone
import sqlite3

VERSION = "v118_retire_size_relay_jobs"
RETIRED_JOB_KIND = "strm_video_size_maintain"


def replay(conn: sqlite3.Connection, stamp: str) -> None:
    if conn.execute("SELECT 1 FROM schema_migration WHERE version=?", (VERSION,)).fetchone():
        return
    if not conn.in_transaction:
        raise RuntimeError("job_retirement_requires_transaction")
    conn.execute("ALTER TABLE job_run ADD COLUMN retired_at TEXT")
    conn.execute(
        "UPDATE job_run SET retired_at=? WHERE kind=?", (stamp, RETIRED_JOB_KIND),
    )
    conn.execute(
        """INSERT INTO job_event(id,job_id,stage,from_state,to_state,detail,created_at)
           SELECT 'v118-retired:' || id,id,'retired',state,'cancelled','该作业已退役，执行已停止',?
           FROM job_run WHERE retired_at=? AND state NOT IN ('succeeded','failed','cancelled')""",
        (stamp, stamp),
    )
    conn.execute(
        """UPDATE job_run SET state='cancelled', stage='retired', completed_at=?, updated_at=?,
           lease_until=NULL, next_run_at=NULL, cancel_requested=1
           WHERE retired_at=? AND state NOT IN ('succeeded','failed','cancelled')""",
        (stamp, stamp, stamp),
    )
    conn.execute("INSERT INTO schema_migration(version,applied_at) VALUES(?,?)", (VERSION, stamp))


def apply(conn: sqlite3.Connection) -> None:
    replay(getattr(conn, "conn", conn), datetime.now(timezone.utc).isoformat())

"""Local eligibility, bounded search evidence and per-task retry deadlines."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.pipeline_store import iso, parse_iso, utcnow
from app.pipeline_store.resource_waits import latest_task_event_sql
from app.repositories import write_transaction
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.services.episode_identity.rematch import has_execution_evidence


# Do not shorten a lease, clear an operator choice, resume a receipt or retry
# a submit. The only external work performed by a gap job is discovery.
_WAITING = f"""
    FROM pipeline_task LEFT JOIN episode_gap_plan p ON p.task_id=pipeline_task.id
    WHERE media_kind='tv' AND completion_policy='asset_delivery_v1'
      AND (state='waiting_resource' OR (state='pending_search' AND next_run_at IS NOT NULL
           AND ({latest_task_event_sql('pipeline_task.id', 'event.stage')})='link_check'))
      AND lease_until IS NULL AND history_hidden_at IS NULL
      AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
      AND transfer_job_id IS NULL AND delivery_reservation_id IS NULL
      AND selected_candidate_id IS NULL AND forced_candidate_id IS NULL
      AND retry_transfer_id IS NULL AND delivery_intent_id IS NULL AND delivery_receipt_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM transfer_job_task tj WHERE tj.task_id=pipeline_task.id)
      AND NOT EXISTS (SELECT 1 FROM episode_cutover_owner owner WHERE owner.task_id=pipeline_task.id)
      AND EXISTS (SELECT 1 FROM episode_task_binding b WHERE b.task_id=pipeline_task.id)
      AND {ACTIVE_SUBSCRIPTION_SQL}
"""
_DUE = " AND (p.next_search_at IS NULL OR p.next_search_at<=?)"


def enabled(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM automation_schedule WHERE id='resource.refresh' AND enabled=1").fetchone() is not None


def planned_search_times(conn: sqlite3.Connection, task_ids: list[str]) -> dict[str, str]:
    """Read a real next-search plan for an eligible task, never a polling/cache TTL."""
    if not task_ids or not enabled(conn):
        return {}
    rows = conn.execute("SELECT pipeline_task.id,p.next_search_at " + _WAITING +
        " AND p.next_search_at IS NOT NULL AND pipeline_task.id IN (SELECT value FROM json_each(?))",
        (json.dumps(task_ids),))
    return {row["id"]: row["next_search_at"] for row in rows
            if not has_execution_evidence(conn, row["id"])}


def has_due(conn: sqlite3.Connection, now: datetime) -> bool:
    return conn.execute("SELECT 1 " + _WAITING + _DUE + " LIMIT 1", (iso(now),)).fetchone() is not None


def searchable_tasks(conn: sqlite3.Connection, task_ids: list[str] | None = None,
                     *, due: datetime | None = None) -> list[dict]:
    sql = "SELECT pipeline_task.*, p.attempts AS gap_attempts, p.last_search_at " + _WAITING
    args = []
    if task_ids is not None:
        sql += " AND pipeline_task.id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(task_ids))
    if due:
        sql += _DUE
        args.append(iso(due))
    sql += " ORDER BY COALESCE(p.next_search_at, pipeline_task.created_at), pipeline_task.id"
    return [dict(r) for r in conn.execute(sql, args) if not has_execution_evidence(conn, r["id"])]


@dataclass(frozen=True)
class Evidence:
    source: str
    query: str
    scope: str
    hits: int
    status: str
    complete: bool = True
    retry_at: str | None = None
    # Only a live PanSou query advances the rotation on an incomplete round.
    queried: bool = False


def age_days(task: dict, now: datetime) -> int:
    return max(0, (now - (parse_iso(task["created_at"]) or now)).days)


def next_search(task: dict, now: datetime, evidence: list[Evidence]) -> datetime:
    age = age_days(task, now)
    attempt = task.get("gap_attempts") or 0
    delay = (timedelta(hours=2) if attempt == 0 else timedelta(hours=6) if attempt == 1
             else timedelta(days=7 if age >= 30 else 1))
    retries = [parse_iso(e.retry_at) for e in evidence if not e.complete and e.retry_at]
    dates = [r for r in retries if r and r > now]
    # A paging cursor can be continued early. The provider owns its own
    # cooldown so a single unavailable source does not stall the others.
    return max(now + timedelta(minutes=5), min(now + delay, *dates)) if dates else now + delay


def save_round(conn: sqlite3.Connection, tasks: list[dict], evidence: list[Evidence],
               *, blocked: bool = False) -> None:
    now = utcnow()
    if blocked:
        status = "waiting"
    elif not evidence:
        status = "unconfigured"
    else:
        status = "unavailable" if all(e.complete for e in evidence) else "partial"
    advance = status == "unavailable" or (status == "partial" and any(e.queried for e in evidence))
    with write_transaction(conn):
        for task in tasks:
            tid = task["id"]
            # A reset may have removed the demand during external I/O.
            if not conn.execute("SELECT 1 FROM pipeline_task WHERE id=?", (tid,)).fetchone():
                continue
            deadline = now + timedelta(minutes=15) if blocked else next_search(task, now, evidence)
            conn.execute("""INSERT INTO episode_gap_plan(task_id,next_search_at,last_search_at,attempts,status)
                VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                next_search_at=excluded.next_search_at, last_search_at=COALESCE(excluded.last_search_at,last_search_at),
                attempts=attempts+excluded.attempts, status=excluded.status""",
                (tid, iso(deadline), iso(now) if evidence else None, int(advance), status))
            conn.executemany("""INSERT INTO episode_gap_search(task_id,source,query,scope,checked_at,hits,status)
                                VALUES(?,?,?,?,?,?,?)""",
                             [(tid, e.source, e.query, e.scope, iso(now), e.hits, e.status) for e in evidence])
            conn.execute("""DELETE FROM episode_gap_search WHERE task_id=? AND id IN (
                SELECT id FROM episode_gap_search WHERE task_id=? ORDER BY id DESC LIMIT -1 OFFSET 24)""", (tid, tid))

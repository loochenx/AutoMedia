"""Batch-read the latest resource-wait evidence for active media tasks."""

from collections.abc import Sequence
import json
import sqlite3
from typing import Any

from .common import parse_iso


NUMBERING_WAIT_STAGE = "resource_numbering"
NUMBERING_WAIT_DETAIL = "尚无该集经过核对的资源。"

# Older search events recorded this reason in the detail instead of the stage.
NUMBERING_WAIT_EVENT_SQL = f"""
event.to_state='waiting_resource' AND (
    event.stage='{NUMBERING_WAIT_STAGE}' OR (
        event.stage='search' AND substr(event.detail, 1, {len(NUMBERING_WAIT_DETAIL)})='{NUMBERING_WAIT_DETAIL}'
    )
) AND task.episode>0 AND EXISTS (
    SELECT 1 FROM subscription
    WHERE id=task.subscription_id AND enabled=1 AND archived_at IS NULL
)
"""


def latest_task_event_sql(task_id: str, columns: str = "event.id") -> str:
    return f"""SELECT {columns} FROM pipeline_event event WHERE event.task_id={task_id}
               ORDER BY event.created_at DESC, event.id DESC LIMIT 1"""


RAW_NUMBERING_SQL = f"""
CASE WHEN task.state='waiting_resource'
    AND COALESCE(task.delivery_hold_reason, '')=''
    AND COALESCE(task.episode_hold_reason, '')=''
    AND COALESCE(task.lease_until, '')=''
    AND substr(COALESCE(task.completion_policy, ''), 1, 7)<>'legacy_'
THEN (
    {latest_task_event_sql('task.id', NUMBERING_WAIT_EVENT_SQL)}
) END
"""


def actionable_numbering_task_ids(conn: sqlite3.Connection, candidates: list[str] | None = None) -> set[str]:
    """Evaluate task bindings and numbering proposals against the same SQLite snapshot."""
    if conn.in_transaction:
        return _numbering_tasks_in_snapshot(conn, candidates)
    # Plain GETs own a connection, not a transaction: SELECT alone does not
    # open a snapshot across statements. Never finish a caller's transaction.
    conn.execute("BEGIN")
    try:
        return _numbering_tasks_in_snapshot(conn, candidates)
    finally:
        conn.rollback()


def _numbering_tasks_in_snapshot(conn: sqlite3.Connection, candidates: list[str] | None) -> set[str]:
    from app.job_center.constants import PIPELINE_VISIBLE_SQL

    scope = "AND task.id IN (SELECT value FROM json_each(?))" if candidates is not None else ""
    rows = conn.execute(
        f"""WITH media_base AS (
              SELECT task.id, task.season, task.episode, {RAW_NUMBERING_SQL} AS source_numbering_wait
                FROM pipeline_task task
               WHERE task.state='waiting_resource' AND {PIPELINE_VISIBLE_SQL} {scope}
            )
            SELECT m.id, m.season, m.episode, b.episode_id, s.primary_tmdb_id
              FROM media_base m
              JOIN episode_task_binding b
                ON b.task_id = m.id AND b.output_season = m.season AND b.output_episode = m.episode
              JOIN episode_identity e ON e.id = b.episode_id
              JOIN episode_series s ON s.id = e.series_id
             WHERE m.source_numbering_wait
               AND s.primary_tmdb_id=b.output_tmdb_id""",
        (json.dumps(candidates),) if candidates is not None else (),
    ).fetchall()
    if not rows:
        return set()
    from app.services.episode_identity.numbering_review import work_preview

    by_tmdb: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        by_tmdb.setdefault(int(row["primary_tmdb_id"]), []).append(row)
    actionable: set[str] = set()
    for tmdb_id, tasks in by_tmdb.items():
        proposals = work_preview(conn, tmdb_id).get("proposals") or []
        covered = {
            (pair["targetSeason"], pair["targetEpisode"], pair["episodeId"])
            for proposal in proposals
            for pair in proposal.get("pairs") or ()
            if not pair.get("alreadyConfirmed")
        }
        if not covered:
            continue
        for row in tasks:
            if (row["season"], row["episode"], row["episode_id"]) in covered:
                actionable.add(row["id"])
    return actionable


def resource_waits(conn: sqlite3.Connection, tasks: Sequence[dict[str, Any]], *, automatic_search: bool = True) -> dict[str, dict[str, str]]:
    """Expose a manual review only when the exact bound episode has live evidence."""
    waits = recorded_resource_waits(conn, tasks)
    candidates = [key for key, wait in waits.items() if wait["reason"] == "source_numbering"]
    if candidates:
        # Job list rows already carry the same evidence result used for SQL pagination.
        if all("source_numbering_wait" in task for task in tasks):
            actionable = {task["id"] for task in tasks if task["source_numbering_wait"]}
        else:
            actionable = actionable_numbering_task_ids(conn, candidates)
        for key in candidates:
            if key not in actionable:
                waits[key] = {"reason": "no_verified_resource"}
    # Only project dates belonging to the *current* persisted search plan. A link
    # Retry-After is not an ETA and must not be conflated with a plan deadline.
    no_source = [key for key, wait in waits.items() if wait["reason"] == "no_verified_resource"]
    if automatic_search and no_source:
        from app.services.episode_gaps import planned_search_times
        for key, when in planned_search_times(conn, no_source).items():
            waits[key]["nextSearchAt"] = when
    return waits


def recorded_resource_waits(conn: sqlite3.Connection, tasks: Sequence[dict[str, Any]]) -> dict[str, dict[str, str]]:
    waiting = {
        task["id"]: task for task in tasks
        if not (task.get("delivery_hold_reason") or task.get("episode_hold_reason")
                or task.get("lease_until") or str(task.get("completion_policy") or "").startswith("legacy_"))
        and (task["state"] == "waiting_resource" or task["state"] == "pending_search" and task.get("next_run_at"))
    }
    if not waiting:
        return {}
    rows = conn.execute(
        f"""SELECT task.id AS task_id, event.stage, event.to_state, event.created_at,
                   ({NUMBERING_WAIT_EVENT_SQL}) AS numbering
           FROM json_each(?) ids JOIN pipeline_task task ON task.id=ids.value
           LEFT JOIN pipeline_event event ON event.id=({latest_task_event_sql('task.id')})""",
        (json.dumps(list(waiting)),),
    )
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        task = waiting[row["task_id"]]
        if task["state"] == "waiting_resource":
            result[task["id"]] = {"reason": "source_numbering" if row["numbering"] else "no_verified_resource"}
        elif row["stage"] == "link_check" and row["to_state"] == "pending_search":
            retry = parse_iso(task["next_run_at"])
            recorded = parse_iso(row["created_at"])
            if retry and recorded and retry > recorded:
                result[task["id"]] = {"reason": "link_backoff", "retryAt": task["next_run_at"]}
    return result

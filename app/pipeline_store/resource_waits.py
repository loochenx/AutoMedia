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


def resource_waits(conn: sqlite3.Connection, tasks: Sequence[dict[str, Any]]) -> dict[str, dict[str, str]]:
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

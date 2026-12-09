"""Batch-read the latest resource-wait evidence for active media tasks."""

from collections.abc import Sequence
import json
import sqlite3
from typing import Any

from .common import parse_iso


NUMBERING_WAIT_STAGE = "resource_numbering"
NUMBERING_WAIT_DETAIL = "尚无该集经过核对的资源。"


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
        """SELECT ids.value AS task_id, event.stage, event.to_state, event.detail, event.created_at
           FROM json_each(?) ids LEFT JOIN pipeline_event event ON event.id=(
               SELECT id FROM pipeline_event WHERE task_id=ids.value ORDER BY created_at DESC, id DESC LIMIT 1
           )""",
        (json.dumps(list(waiting)),),
    )
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        task = waiting[row["task_id"]]
        if task["state"] == "waiting_resource":
            # Before the reason had a stage, the search event carried this fixed prefix.
            numbering = row["to_state"] == "waiting_resource" and (
                row["stage"] == NUMBERING_WAIT_STAGE or (
                    row["stage"] == "search" and (row["detail"] or "").startswith(NUMBERING_WAIT_DETAIL)
                )
            )
            result[task["id"]] = {"reason": "source_numbering" if numbering else "no_verified_resource"}
        elif row["stage"] == "link_check" and row["to_state"] == "pending_search":
            retry = parse_iso(task["next_run_at"])
            recorded = parse_iso(row["created_at"])
            if retry and recorded and retry > recorded:
                result[task["id"]] = {"reason": "link_backoff", "retryAt": task["next_run_at"]}
    return result

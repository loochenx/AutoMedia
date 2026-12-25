"""Read the same episode work from gaps and media task detail."""
from __future__ import annotations

import json
import sqlite3

from app.repositories import write_transaction

ACTIVE = ("queued", "running", "waiting_retry")

# Discovery is performed once per show and shared by several episode jobs.
# Store a fact, not a request for the user to confirm each participating episode.
CHANNEL_HITS = "检索渠道有返回"
LEGACY_CHANNEL_HITS = "检索到资源，待核对匹配"
CHANNEL_HISTORY = "检索渠道有返回，未核实到具体分集"


def search_relations(conn: sqlite3.Connection, task_ids: list[str], *, active_only: bool = False) -> dict[str, dict]:
    if not task_ids:
        return {}
    rows = conn.execute(
        """SELECT r.item_id,j.id,j.state,j.updated_at,j.next_run_at,r.title AS episode_result
           FROM json_each(?) ids
           JOIN job_relation r ON r.item_type='pipeline_task' AND r.item_id=ids.value
           JOIN job_run j ON j.id=r.job_id
           WHERE r.relation_type='gap_search' AND j.kind='episode_gap_search'
             AND (?=0 OR (r.title IS NULL AND j.state IN ('queued','running','waiting_retry')))
           ORDER BY (r.title IS NOT NULL OR j.state NOT IN ('queued','running','waiting_retry')),j.created_at DESC,j.id DESC""",
        (json.dumps(task_ids), int(active_only)),
    )
    result: dict[str, dict] = {}
    for row in rows:
        task_id = row["item_id"]
        item = dict(row)
        if item["episode_result"]:
            item.update(state="succeeded", next_run_at=None)
        result.setdefault(task_id, item)
    return result


def episode_activity(conn: sqlite3.Connection, task_to_transfer: dict[str, str | None]) -> dict[str, dict]:
    if not task_to_transfer:
        return {}
    searches = search_relations(conn, list(task_to_transfer))
    transfers = {tid for tid in task_to_transfer.values() if tid}
    reviews: dict[str, dict] = {}
    for row in conn.execute(
        """SELECT j.target_id,j.id,j.state,j.updated_at,j.next_run_at
           FROM json_each(?) ids JOIN job_run j ON j.target_id=ids.value
           WHERE j.kind='episode_gap_review' AND j.state IN ('queued','running','waiting_retry')
           ORDER BY j.created_at DESC,j.id DESC""",
        (json.dumps(sorted(transfers)),),
    ):
        reviews.setdefault(row["target_id"], dict(row))
    results = {}
    for task_id, transfer in task_to_transfer.items():
        search = searches.get(task_id)
        review = reviews.get(transfer or "")
        if search and search["state"] in ACTIVE:
            row, kind = search, "search"
        elif review:
            row, kind = review, "review"
        elif search:
            row, kind = search, "search"
        else:
            continue
        raw_result = row.get("episode_result")
        shared_hits = kind == "search" and raw_result in (CHANNEL_HITS, LEGACY_CHANNEL_HITS)
        results[task_id] = {
            "jobId": row["id"], "kind": kind, "state": row["state"], "updatedAt": row["updated_at"],
            "nextRunAt": row["next_run_at"] if row["state"] == "waiting_retry" else None,
            "result": CHANNEL_HISTORY if shared_hits else raw_result,
            "resultScope": "channels" if shared_hits else None,
        }
    return results


def save_search_scope(conn: sqlite3.Connection, job_id: str, ids: list[str], now: str) -> None:
    with write_transaction(conn):
        conn.executemany(
            """INSERT OR IGNORE INTO job_relation(job_id,item_type,item_id,relation_type,created_at)
               VALUES (?,'pipeline_task',?,'gap_search',?)""",
            [(job_id, task_id, now) for task_id in ids],
        )

def record_search_result(conn: sqlite3.Connection, job_id: str, ids: list[str], result: str) -> None:
    conn.executemany(
        """UPDATE job_relation SET title=?
           WHERE job_id=? AND item_type='pipeline_task' AND item_id=? AND relation_type='gap_search'""",
        [(result, job_id, task_id) for task_id in ids],
    )


def search_request(conn: sqlite3.Connection, request_id: str) -> dict | None:
    row = conn.execute(
        """SELECT r.job_id,r.title FROM job_relation r JOIN job_run j ON j.id=r.job_id
           WHERE r.item_type='gap_request' AND r.item_id=? AND r.relation_type='accepted'
             AND j.kind='episode_gap_search' LIMIT 1""", (request_id,),
    ).fetchone()
    return {"jobId": row["job_id"], **json.loads(row["title"])} if row else None


def save_search_request(conn: sqlite3.Connection, job_id: str, request: tuple[str, str], count: int, now: str) -> None:
    request_id, fingerprint = request
    conn.execute(
        """INSERT INTO job_relation(job_id,item_type,item_id,relation_type,title,created_at)
           VALUES (?,'gap_request',?,'accepted',?,?)""",
        (job_id, request_id, json.dumps({"fingerprint": fingerprint, "acceptedCount": count}), now),
    )

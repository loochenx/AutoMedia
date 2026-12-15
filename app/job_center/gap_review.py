"""Scheduled inspection of completed receives, separate from pre-transfer retries."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.pipeline_store import iso
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.services.episode_gap_query import verified_gap_ids
from app.services.episode_gaps import save_round
from app.services.gap_insights import recommendations
from app.services.library_inventory import InventoryUnavailable
from app.services.pan115 import Pan115DirectoryError
from app.services.pan115_guard import (
    Pan115CircuitOpenError, Pan115CredentialError, Pan115PermanentError,
    Pan115RiskError, Pan115TransientError,
)

if TYPE_CHECKING:
    from .gap_jobs import GapJobs


_REVIEW = f"""
    FROM pipeline_task JOIN transfer_job j ON j.id=pipeline_task.transfer_job_id
    JOIN episode_task_binding b ON b.task_id=pipeline_task.id
    LEFT JOIN episode_gap_plan p ON p.task_id=pipeline_task.id
    WHERE pipeline_task.media_kind='tv' AND pipeline_task.state='failed'
      AND pipeline_task.failure_code IN ('file_not_matched','file_identity_unconfirmed','file_target_conflict')
      AND pipeline_task.completion_policy='asset_delivery_v1'
      AND pipeline_task.lease_until IS NULL AND pipeline_task.history_hidden_at IS NULL
      AND pipeline_task.delivery_hold_reason IS NULL AND pipeline_task.episode_hold_reason IS NULL
      AND pipeline_task.delivery_reservation_id IS NOT NULL
      AND j.state='completed' AND j.receive_phase='completed'
      AND {ACTIVE_SUBSCRIPTION_SQL}
"""


def enqueue_review(jobs: GapJobs, now: datetime) -> None:
    conn = jobs.conn
    if conn.execute("""SELECT 1 FROM job_run WHERE kind='episode_gap_review'
            AND state IN ('queued','running','waiting_retry','waiting_user') LIMIT 1""").fetchone():
        return
    # A shared pack needs one remote listing. Even a failed inspection is
    # throttled across scheduler ticks and process restarts.
    row = conn.execute("SELECT j.id " + _REVIEW + """
        AND NOT EXISTS (SELECT 1 FROM job_run r WHERE r.kind='episode_gap_review'
                        AND r.target_id=j.id AND r.created_at>?)
        AND NOT EXISTS (SELECT 1 FROM transfer_file_review_outcome o WHERE o.transfer_job_id=j.id
                        AND o.transfer_version=j.updated_at AND o.finished=1)
        ORDER BY j.updated_at,j.id LIMIT 1""", (iso(now - timedelta(days=1)),)).fetchone()
    if row:
        jobs.center.store.enqueue(module="resources", kind="episode_gap_review", title="核对原转存",
                                  source="scheduled", target_type="transfer", target_id=row[0], priority=80)


def _verified_tasks(conn: sqlite3.Connection, jobs: GapJobs, transfer_id: str) -> list[dict]:
    rows = conn.execute("""SELECT pipeline_task.*,p.attempts AS gap_attempts,
                        CASE WHEN json_valid(j.submit_result_json)
                             THEN json_extract(j.submit_result_json,'$.snapshotTruncated') END AS truncated
                        """ + _REVIEW +
                        " AND j.id=? ORDER BY p.last_search_at,pipeline_task.id", (transfer_id,))
    tasks = [dict(row) for row in rows]
    ids = verified_gap_ids(conn, jobs.pipeline.snapshots, tasks)
    return [task for task in tasks if task["id"] in ids]


async def review_transfer(jobs: GapJobs, job: dict) -> None:
    if not jobs.automatic():
        return
    engine = jobs.pipeline
    recovery = engine.transfer_recovery
    check = jobs.center._checkpoint
    check(job["id"])
    try:
        tasks = _verified_tasks(jobs.conn, jobs, job["target_id"])
        for task in tasks:
            if not task["truncated"]:
                continue
            review = recovery.review(task["id"])
            if review.can_recheck_files and review.transfer_version and review.transfer_id == job["target_id"]:
                try:
                    await recovery.recheck_manifest(task["id"], task_version=review.task_version,
                                                    transfer_version=review.transfer_version)
                except (ValueError, Pan115CircuitOpenError, Pan115CredentialError, Pan115PermanentError,
                        Pan115RiskError, Pan115TransientError, Pan115DirectoryError):
                    # Only swallow a recorded result for this exact generation;
                    # a stale request, cancellation or programming error must not count.
                    outcome = recovery.review(task["id"]).file_check_outcome
                    if not outcome or outcome == review.file_check_outcome:
                        raise
                    jobs.center.store.progress(job["id"], "review", outcome["reason"])
                check(job["id"])
                tasks = _verified_tasks(jobs.conn, jobs, job["target_id"])
                break
    except InventoryUnavailable:
        jobs.center.store.progress(job["id"], "inventory", "库存待核对，已跳过原转存检查")
        return

    # Never issue replacement or recovery commands from a discovery job.
    # Discover at most one subscription per run and reuse the existing locks.
    missing: list[dict] = []
    for task in tasks:
        check(job["id"])
        if missing and task["subscription_id"] != missing[0]["subscription_id"]:
            continue
        review = recovery.review(task["id"])
        # Discovery may run without authorization to replace. It indexes leads
        # only, and must leave the original reservation and task untouched.
        if review.transfer_id != job["target_id"] or not (review.can_replace_source or review.file_check_outcome):
            continue
        sub = engine.subscription_repo.get(task["subscription_id"])
        if sub and not recommendations(engine.search, task, sub):
            missing.append(task)
    if not missing or not jobs.automatic():
        return
    async with jobs.center._pansou_lock:
        check(job["id"])
        sub = engine.subscription_repo.get(missing[0]["subscription_id"])
        if not sub or not jobs.automatic():
            return
        try:
            fresh = _verified_tasks(jobs.conn, jobs, job["target_id"])
        except InventoryUnavailable:
            return
        versions = {t["id"]: t["updated_at"] for t in missing}
        current = []
        for task in fresh:
            if versions.get(task["id"]) != task["updated_at"]:
                continue
            review = recovery.review(task["id"])
            if (review.can_replace_source or review.file_check_outcome) and not recommendations(engine.search, task, sub):
                current.append(task)
        if current:
            facts = await jobs.discover(job, sub, current[0], True)
            check(job["id"])
            save_round(jobs.conn, current, facts)

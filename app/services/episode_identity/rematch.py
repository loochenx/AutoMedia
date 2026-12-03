"""Re-evaluate a cancelled demand using its original subscription coordinates."""
import sqlite3
from datetime import datetime, timedelta

from app.application.pipeline_delivery_context import DeliveryContextError
from app.pipeline_store import PipelineStore, iso

from .store import EpisodeIdentityStore


class RematchAlreadyInLibrary(DeliveryContextError):
    """Pass the verified inventory evidence out of the rolled-back task insertion."""

    def __init__(self, series_id: str, file: dict):
        super().__init__("episode_output_not_ready")
        self.series_id = series_id
        self.file = file


def has_execution_evidence(conn: sqlite3.Connection, task_id: str) -> bool:
    """A delayed receipt may arrive after cancellation and before a rematch."""
    return conn.execute("""
        WITH original AS (SELECT * FROM pipeline_task WHERE id=:id),
        reservation AS (SELECT r.* FROM delivery_reservation r JOIN original t ON t.delivery_reservation_id=r.id),
        transfers AS (
            SELECT transfer_job_id FROM original UNION SELECT transfer_job_id FROM reservation
            UNION SELECT transfer_job_id FROM transfer_job_task WHERE task_id=:id)
        SELECT 1 FROM original
        WHERE delivery_intent_id IS NOT NULL OR delivery_receipt_id IS NOT NULL
           OR organizer_intent_json IS NOT NULL OR organizer_proof_json IS NOT NULL
           OR cloud_file_id IS NOT NULL OR transferred_cloud_file_id IS NOT NULL
           OR delivery_hold_reason IS NOT NULL
           OR EXISTS (SELECT 1 FROM reservation WHERE submit_attempt_count>0
                      OR phase IN ('reconcile_required','submitted','completed'))
           OR EXISTS (SELECT 1 FROM delivery_transfer_submit_guard WHERE transfer_job_id IN transfers)
           OR EXISTS (SELECT 1 FROM transfer_job WHERE id IN transfers AND (
               state!='pending' OR submitted_at IS NOT NULL OR NULLIF(provider_receive_id,'') IS NOT NULL
               OR submit_result_json IS NOT NULL OR COALESCE(discovered_files_json,'[]')!='[]'
               OR COALESCE(provider_file_refs_json,'[]')!='[]'))
        """, {"id": task_id}).fetchone() is not None


# Use the subscription's current scope even if it changed while the job was queued.
_READY_DEMAND = """
    FROM episode_mapping_rematch r
    JOIN pipeline_task t ON t.id=r.task_id AND t.subscription_id=r.subscription_id
    JOIN subscription sub ON sub.id=r.subscription_id AND sub.tmdb_id=t.tmdb_id
    JOIN episode_external_series member ON member.tmdb_id=t.tmdb_id
    JOIN episode_execution_scope scope ON scope.series_id=member.series_id
    WHERE r.state='pending' AND t.state='cancelled' AND scope.state='enabled'
      AND t.media_kind='tv' AND sub.kind='tv' AND sub.enabled=1 AND sub.archived_at IS NULL
      AND sub.reconcile_token IS NULL AND t.episode>=COALESCE(sub.start_episode,1)
      AND (sub.season=t.season OR (sub.season IS NULL AND t.season>0))
"""


def _execution_enabled(conn: sqlite3.Connection) -> bool:
    from . import EXECUTION_SUPPORTED
    return EXECUTION_SUPPORTED and EpisodeIdentityStore(conn).execution_enabled()


def due_rematches(conn: sqlite3.Connection, now: datetime) -> list[str]:
    if not _execution_enabled(conn):
        return []
    rows = conn.execute("SELECT r.task_id " + _READY_DEMAND + """
        AND r.task_id NOT IN (
            SELECT target_id FROM job_run WHERE kind='episode_mapping_rematch'
              AND target_type='pipeline_task' AND target_id IS NOT NULL
              AND (state IN ('queued','running','waiting_retry','waiting_user')
                   OR (state IN ('failed','cancelled') AND updated_at>?)))
        ORDER BY r.updated_at,r.task_id LIMIT 25""", (iso(now - timedelta(hours=1)),))
    return [row["task_id"] for row in rows]


def rematch_task(conn: sqlite3.Connection, task_id: str, tasks: PipelineStore) -> tuple[str, dict | None]:
    """The inventory decision, V2 binding and queue disposition share one write boundary."""
    if not conn.in_transaction:
        raise RuntimeError("episode_rematch_requires_transaction")
    row = conn.execute("SELECT sub.*, t.season request_season, t.episode request_episode, "
                       "r.association_id " + _READY_DEMAND + " AND r.task_id=?",
                       (task_id,)).fetchone()
    if row is None or not _execution_enabled(conn):
        return "当前没有可重新匹配的需求", None

    try:
        task, created = tasks.create_task(dict(row), row["request_season"], row["request_episode"])
    except RematchAlreadyInLibrary as present:
        EpisodeIdentityStore(conn).record_event(present.series_id, "episode_rematch_already_present", {
            "previousTaskId": task_id, "associationId": row["association_id"],
            "episodeId": present.file["episode_id"], "assetVersionId": present.file["version_id"],
            "scanId": present.file["last_seen_scan_id"],
        })
        conn.execute("DELETE FROM episode_mapping_rematch WHERE task_id=?", (task_id,))
        return "本集已在库，已结束重新匹配", None
    if not created:
        raise DeliveryContextError("identity_rematch_active_task")
    # Also fail closed for a store without a V2 initializer.
    if conn.execute("SELECT state FROM episode_mapping_rematch WHERE task_id=?", (task_id,)).fetchone()[0] != "queued":
        raise DeliveryContextError("episode_output_not_ready")
    return "已按当前编号创建替代任务", task

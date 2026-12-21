"""Replace a completed, wrong-episode receive without resuming an obsolete delivery."""
from __future__ import annotations

from dataclasses import asdict
import json
import sqlite3

from app.application.pipeline_delivery_context import (
    FrozenDeliveryContext, FrozenDeliveryContextV2, validate_episode_binding,
)
from app.contracts.episode_identity import digest
from app.domain import resource_share_hash
from app.pipeline_store import PipelineStore, iso
from app.services.episode_identity.execution_files import (
    _complete_manifest, _received_manifest, _videos_exclude_target, original_received_transfer,
)
from app.services.episode_identity.files import capture_original_files, resolve_file_coordinates
from app.services.episode_identity.manual_preview import work_titles
from app.services.episode_identity.submission import _request


def held_file_review(task: dict) -> bool:
    return (task.get("delivery_hold_reason") == "delivery_binding_changed"
            and task.get("completion_policy") == "asset_delivery_v1" and task.get("media_kind") == "tv"
            and task.get("state") == "transferring" and task.get("failure_stage") == "transfer"
            and task.get("failure_code") == "file_not_matched"
            and bool(task.get("delivery_reservation_id") and task.get("transfer_job_id")))


def replacement_context(store: PipelineStore, task: dict) -> tuple[FrozenDeliveryContextV2, FrozenDeliveryContext]:
    """Capture a new delivery, never transplant a binding into the held task."""
    subscription = store.conn.execute("SELECT * FROM subscription WHERE id=?", (task["subscription_id"],)).fetchone()
    if not held_file_review(task) or not subscription or not store.delivery_context_factory:
        raise ValueError("当前任务无法核对原转存")
    try:
        old = FrozenDeliveryContextV2(**json.loads(task["delivery_context_json"]))
    except (ValueError, TypeError):
        raise ValueError("原交付记录不完整") from None
    validate_episode_binding(store.conn, task, old)
    fresh = store.delivery_context_factory(dict(subscription), task["season"], task["episode"])
    if not fresh or old.schema != 2 or old.tmdb_id != task["tmdb_id"] or old.cloud_root != task.get("frozen_cloud_root") or any(
        getattr(old, key) != getattr(fresh, key) for key in (
            "root_id", "binding_version", "local_root", "cloud_root", "temp_root", "drive_id",
            "credentials_sha256", "signing_key_sha256", "settings_sha256", "redirect_base_url",
            "tmdb_id", "media_kind", "season", "episode",
        )
    ):
        raise ValueError("目录、账号或交付配置已变，请核对原绑定")
    return old, fresh


def verify_inherited_absence(conn: sqlite3.Connection, task: dict, transfer: dict) -> None:
    """Revalidate the immutable cutover request before retiring any demand."""
    original = original_received_transfer(conn, task)
    request = _request(original)
    record = conn.execute("""
        SELECT saved.*,e.series_id,b.episode_id FROM episode_cutover_owner o
        JOIN episode_cutover_request saved ON saved.transfer_id=o.transfer_id
        JOIN episode_task_binding b ON b.task_id=o.task_id
        JOIN episode_identity e ON e.id=b.episode_id
        JOIN delivery_reservation r ON r.id=:reservation AND r.owner_task_id=o.task_id
        JOIN delivery_reservation_claim c ON c.reservation_id=r.id AND c.task_id=o.task_id
        JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=o.transfer_id AND g.leader_reservation_id=r.id
        WHERE o.task_id=:task AND o.transfer_id=:transfer AND (o.source_json IS NULL OR :with_source)
          AND r.phase='completed' AND r.transfer_job_id=o.transfer_id AND c.state='active'
          AND r.chosen_source_sha256=saved.source_hash AND c.source_sha256=saved.source_hash
          AND NOT EXISTS(SELECT 1 FROM episode_transfer_submission WHERE transfer_job_id=o.transfer_id)
          AND NOT EXISTS(SELECT 1 FROM episode_cutover_owner WHERE task_id=o.task_id AND transfer_id<>o.transfer_id)
          AND NOT EXISTS(SELECT 1 FROM transfer_job_task WHERE task_id=o.task_id AND transfer_job_id<>o.transfer_id)
          AND NOT EXISTS(SELECT 1 FROM episode_task_file_evidence WHERE task_id=o.task_id)
          AND NOT EXISTS(SELECT 1 FROM episode_identity_review WHERE task_id=o.task_id)
          AND NOT EXISTS(SELECT 1 FROM completed_transfer_recovery WHERE task_id=o.task_id)
          AND NOT EXISTS(SELECT 1 FROM asset_delivery_receipt WHERE task_id=o.task_id)
    """, {"with_source": task.get("failure_code") == "file_target_conflict", "reservation": task["delivery_reservation_id"], "task": task["id"], "transfer": transfer["id"]}).fetchone()
    if (not record or original["updated_at"] != transfer["updated_at"] or not original["submitted_at"]
            or record["request_sha256"] != digest(asdict(request)) or record["drive_id"] != request.drive_id
            or record["source_hash"] != resource_share_hash(request.url) or record["source_hash"] != original["share_hash"]
            or record["files_json"] != "[]" or not _complete_manifest(original, request.selected_file_ids)
            or any(task.get(key) for key in ("organizer_proof_json", "cloud_path", "pickcode"))):
        raise ValueError("原转存回执或完整清单无法核实，请保留原任务")
    if task.get("failure_code") == "file_target_conflict":
        from app.services.episode_identity.execution_files import received_files_exclude_target

        if not received_files_exclude_target(conn, task, transfer):
            raise ValueError("原清单包含本集或编号不明确，暂不能换源")
        return
    observed = capture_original_files(_received_manifest(original), original["target_dir"])
    matches = resolve_file_coordinates(conn, record["series_id"], observed, work_titles(conn, record["series_id"]))
    videos = [m for m in matches if m.reason != "not_a_video"]
    if not _videos_exclude_target(videos, record["episode_id"]):
        raise ValueError("原清单包含本集或编号不明确，暂不能换源")


def retire_held_task(conn: sqlite3.Connection, task: dict) -> None:
    """Only close the local demand. The original reservation and request remain immutable."""
    if not conn.in_transaction or not held_file_review(task):
        raise ValueError("原任务状态已变化，请重新核对")
    changed = conn.execute("""UPDATE pipeline_task SET state='failed',delivery_hold_reason=NULL,
        delivery_held_at=NULL,lease_until=NULL,updated_at=? WHERE id=? AND updated_at=? AND state='transferring'
        AND delivery_hold_reason='delivery_binding_changed' AND transfer_job_id=?""",
        (iso(), task["id"], task["updated_at"], task["transfer_job_id"]))
    if changed.rowcount != 1:
        raise ValueError("原任务状态已变化，请重新核对")

"""Deliver one frozen task without provider or presentation dependencies."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any, Callable

from app.application.asset_delivery import AssetDelivery, AssetDeliveryError
from app.application.pipeline_delivery_context import read_delivery_key, validate_delivery_context
from app.contracts.asset_delivery import DeliveryRequest
from app.domain import TaskState
from app.pipeline_store import PipelineStore
from app.services.strm import build_strm_url


def deliver_pipeline_asset(
    conn: sqlite3.Connection, task_id: str, *, config_getter: Callable[[], Any],
    drives_getter: Callable[[], list[dict]], signing_key_path: Path,
) -> Path:
    """Persist intent, publish idempotently, then commit all delivery facts.

    Re-reading the frozen context immediately before filesystem I/O and commit
    protects recovery from settings, mount, credential and signing-key changes.
    """
    store = PipelineStore(conn)

    def context_for(task: dict):
        context = validate_delivery_context(
            conn, config_getter(), drives_getter(), task, signing_key_path=signing_key_path,
        )
        if context is None:
            raise AssetDeliveryError("delivery_policy_not_enabled")
        return context

    task = store.get_task(task_id)
    context = context_for(task)
    relative = AssetDelivery._expected_relative_path(context.cloud_root, task["cloud_path"])
    if task.get("expected_relative_path") not in {None, relative}:
        raise AssetDeliveryError("delivery_cloud_mapping_conflict")
    if task["state"] == TaskState.PENDING_STRM.value:
        store.transition(task_id, TaskState.GENERATING_STRM, "asset_delivery", "准备资产写入意图")
    elif task["state"] not in {TaskState.GENERATING_STRM.value, TaskState.PENDING_DELIVERY.value}:
        raise AssetDeliveryError("delivery_task_state_conflict")
    key = read_delivery_key(signing_key_path)
    content = build_strm_url(context.redirect_base_url, task['cloud_path'], task['pickcode'], context.drive_id, key=key)
    payload = content.encode()
    store.set_fields(task_id, expected_relative_path=relative)
    delivery = AssetDelivery(conn)
    intent = delivery.prepare(DeliveryRequest(
        task_id=task_id, root_id=context.root_id, relative_path=relative,
        frozen_cloud_root=context.cloud_root, binding_version=context.binding_version,
        transfer_job_id=task["transfer_job_id"], expected_sha256=hashlib.sha256(payload).hexdigest(),
        expected_size=len(payload),
    ))

    def validate_claims() -> None:
        # One write intent may complete several tasks. Every claimant must
        # still match its own frozen context, including on another task's retry.
        for row in conn.execute("SELECT task_id FROM artifact_write_claim WHERE intent_id=?", (intent.id,)):
            context_for(store.get_task(row["task_id"]))

    with delivery.execution(intent.id):
        validate_claims()
        verification = delivery.publish_file(intent.id, content, signing_key=key, drive_ids=frozenset({context.drive_id}))
        validate_claims()
        delivery.commit(verification)
    return Path(context.local_root) / relative

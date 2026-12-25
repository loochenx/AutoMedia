"""Bounded local inbox evidence, never an authorization to replace or recheck."""
import json
import sqlite3
from typing import Any

from app.application.held_transfer import verify_inherited_absence
from app.application.pipeline_delivery_context import FrozenDeliveryContextV2, validate_recorded_task_context
from app.services.episode_eligibility import subscription_wants_task
from app.services.episode_identity.execution_files import received_files_exclude_target


# Listing a page must never turn into a provider check or a full-library scan.
# For large/unknown evidence show the generic entry; detail computes capabilities.
MAX_BINDING_CHECKS = 12
MAX_ABSENCE_CHECKS = 4
MAX_MANIFEST_BYTES = 32_768
MAX_FILES = 16


def annotate_file_reviews(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    ids = [r["ownerId"] for r in rows]
    # Do not retrieve manifests for truncation hints, large batches or unrelated jobs.
    # Query in the inbox's existing read snapshot, so its item IDs and proof agree.
    refs = {r["id"]: r for r in conn.execute("""
        SELECT t.id,t.transfer_job_id,t.failure_code,j.updated_at AS transfer_version,
               j.transfer_type,j.target_dir,j.drive_id,r.root_id,r.binding_version,
               CASE WHEN length(CAST(j.submit_result_json AS BLOB))<=:budget AND json_valid(j.submit_result_json) THEN json_type(j.submit_result_json,'$.snapshotTruncated') END AS truncated,
               length(CAST(j.discovered_files_json AS BLOB)) AS bytes,
               CASE WHEN length(CAST(j.discovered_files_json AS BLOB))<=:budget AND json_valid(j.discovered_files_json)
                    THEN json_array_length(j.discovered_files_json) END AS files,
               EXISTS(SELECT 1 FROM episode_cutover_owner o WHERE o.task_id=t.id AND o.transfer_id=j.id) AS inherited
        FROM pipeline_task t JOIN transfer_job j ON j.id=t.transfer_job_id
        JOIN delivery_reservation r ON r.id=t.delivery_reservation_id AND r.transfer_job_id=j.id
        JOIN asset_root a ON a.id=r.root_id AND a.binding_version=r.binding_version
        JOIN delivery_reservation_claim c ON c.reservation_id=r.id AND c.task_id=t.id AND c.state='active'
        WHERE t.id IN (SELECT value FROM json_each(:ids)) AND t.state='failed' AND t.media_kind='tv'
          AND t.completion_policy='asset_delivery_v1' AND t.episode>0
          AND t.delivery_hold_reason IS NULL AND t.episode_hold_reason IS NULL
          AND t.history_hidden_at IS NULL AND r.drive_id=j.drive_id
          AND (julianday(t.lease_until) IS NULL OR julianday(t.lease_until)<=julianday('now'))
          AND (julianday(r.lease_until) IS NULL OR julianday(r.lease_until)<=julianday('now'))
          AND j.state='completed' AND j.receive_phase='completed' AND r.phase='completed'
          AND CASE WHEN json_valid(t.delivery_context_json) THEN json_extract(t.delivery_context_json,'$.schema') END=2
    """, {"budget": MAX_MANIFEST_BYTES, "ids": json.dumps(ids)})}
    binding_checks, remaining = MAX_BINDING_CHECKS, MAX_ABSENCE_CHECKS
    for item in rows:
        ref = refs.get(item["ownerId"])
        if ref is None or binding_checks <= 0 or ref["truncated"] not in ("true", "false"):
            continue
        binding_checks -= 1
        task = dict(conn.execute("SELECT * FROM pipeline_task WHERE id=?", (ref["id"],)).fetchone())
        try:
            context = validate_recorded_task_context(conn, task)
        except (ValueError, KeyError, TypeError):
            continue
        if (not isinstance(context, FrozenDeliveryContextV2) or not subscription_wants_task(conn, ref["id"])
                or (context.drive_id, context.transfer_target_dir, context.root_id, context.binding_version) !=
                (ref["drive_id"], ref["target_dir"], ref["root_id"], ref["binding_version"])
                or task.get("cloud_drive_id") not in (None, context.drive_id)):
            continue
        if ref["truncated"] == "true" and ref["transfer_type"] in {"magnet", "ed2k"} and ref["failure_code"] in {
            "file_identity_unconfirmed", "file_target_conflict",
        }:
            item["fileEvidence"] = "incomplete_manifest"
            continue
        if (remaining <= 0 or ref["truncated"] != "false" or not ref["files"]
                or ref["files"] > MAX_FILES or ref["bytes"] > MAX_MANIFEST_BYTES):
            continue
        remaining -= 1
        transfer = {"id": ref["transfer_job_id"], "updated_at": ref["transfer_version"]}
        try:
            if ref["inherited"]:
                verify_inherited_absence(conn, task, transfer)
            elif not received_files_exclude_target(conn, task, transfer):
                continue
        except (ValueError, KeyError, TypeError):
            continue  # Missing/stale evidence cannot establish absence.
        item["fileEvidence"] = "excludes_episode"

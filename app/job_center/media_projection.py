"""Media task projection over explicit local facts; no orchestration dependency."""

from __future__ import annotations
import json
import sqlite3
from datetime import datetime
from typing import Any, Dict, Optional
from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.task_status import (
    can_select_task_candidate, requires_episode_source_review, task_failure_message, task_status_fields,
)
from app.domain import transfer_label, transfer_type_for_url
from app.pipeline_store import PipelineStore, utcnow
from .constants import (
    FUNCTION_LABELS,
    PIPELINE_FUNCTIONS,
    PIPELINE_STAGE_INDEX,
    STAGE_FUNCTIONS,
    _safe,
    pipeline_title,
)

_UNFETCHED = object()
_DELIVERY_COLUMNS = (
    "asset_delivered_at",
    "state",
    "updated_at",
    "checked_at",
    "result_json",
    "last_error",
)


class MediaJobProjection:
    # List cards never consume provider responses or frozen context payloads.
    # Keep those large values out of SQLite row conversion and page allocation.
    LIST_COLUMNS = (
        "id", "subscription_id", "tmdb_id", "media_kind", "title", "season", "episode",
        "state", "created_at", "updated_at", "completed_at", "next_run_at", "lease_until",
        "completion_policy", "business_stage", "asset_delivery_status",
        "delivery_hold_reason", "delivery_held_at", "episode_hold_reason", "delivery_receipt_id",
        "delivery_reservation_id", "retryable", "failure_stage", "failure_code", "failure_detail",
        "transfer_job_id", "cloud_file_id", "local_strm_path",
    )

    def __init__(self, conn: sqlite3.Connection, tasks: PipelineStore):
        self.conn, self.tasks = conn, tasks

    def delivery_rows(self, tasks: list[dict]) -> dict[tuple[str, str], dict]:
        receipts = sorted(
            {
                task["delivery_receipt_id"]
                for task in tasks
                if isinstance(task.get("delivery_receipt_id"), str) and task["delivery_receipt_id"]
            }
        )
        result: dict[tuple[str, str], dict] = {}
        for offset in range(0, len(receipts), 400):
            group = receipts[offset : offset + 400]
            rows = self.conn.execute(
                f"""SELECT receipt.id AS receipt_id,receipt.task_id,
                          receipt.committed_at AS asset_delivered_at,
                          observation.state,observation.updated_at,
                          observation.checked_at,observation.result_json,observation.last_error
                     FROM asset_delivery_receipt receipt
                LEFT JOIN presentation_observation observation ON observation.source_receipt_id=receipt.id
                    WHERE receipt.id IN ({",".join("?" for _ in group)})""",
                group,
            )
            for row in rows:
                result.setdefault(
                    (row["receipt_id"], row["task_id"]),
                    {key: row[key] for key in _DELIVERY_COLUMNS},
                )
        return result

    def items(self, tasks: list[dict]) -> list[dict]:
        facts = self.delivery_rows(tasks)
        return [
            self.item(task, delivery=facts.get((str(task.get("delivery_receipt_id") or ""), str(task["id"]))))
            for task in tasks
        ]

    def function(self, task: Dict[str, Any]) -> str:
        row = task
        state = str(row.get("state") or "")
        if state == "cancelled" and "last_event_stage" not in row:
            event = self.conn.execute(
                """SELECT stage FROM pipeline_event
                   WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 1""",
                (task["id"],),
            ).fetchone()
            row = {**task, "last_event_stage": event["stage"] if event else None}
        if state == "failed":
            failure = str(row.get("failure_stage") or "")
            return STAGE_FUNCTIONS.get(failure, "search")
        if state == "cancelled":
            return STAGE_FUNCTIONS.get(str(row.get("last_event_stage") or ""), "search")
        return PIPELINE_FUNCTIONS.get(state, "search")

    def _transfer_summary(self, task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            return None
        try:
            transfer = self.tasks.get_transfer(transfer_id)
        except KeyError:
            return None
        submitted_at = transfer.get("submitted_at")
        elapsed = None
        if submitted_at:
            try:
                elapsed = max(
                    0, int((utcnow() - datetime.fromisoformat(submitted_at)).total_seconds())
                )
            except (TypeError, ValueError):
                elapsed = None
        try:
            related_count = int(self.conn.execute(
                """SELECT COUNT(*) FROM transfer_job_task link
                   JOIN pipeline_task task ON task.id=link.task_id
                   WHERE link.transfer_job_id=?""", (transfer_id,),
            ).fetchone()[0])
        except Exception:
            related_count = 1
        try:
            candidate = self.tasks.selected_candidate(task["id"]) or {}
        except Exception:
            candidate = {}
        failure_code = str(transfer.get("failure_code") or "")
        submit_result = transfer.get("submit_result") or {}
        provider_result = submit_result.get("result") if isinstance(submit_result, dict) else None
        submit_has_remote_fact = bool(
            isinstance(provider_result, dict)
            and (
                provider_result.get("provider_receive_id")
                or provider_result.get("providerReceiveId")
                or provider_result.get("provider_file_refs")
                or provider_result.get("providerFileRefs")
                or provider_result.get("duplicate")
            )
        )
        transfer_type = candidate.get("transfer_type") or transfer_type_for_url(
            candidate.get("url") or ""
        )
        transfer_url = candidate.get("transfer_url") or candidate.get("url")
        return {
            "transferState": transfer.get("receive_phase") or transfer.get("state"),
            "providerState": transfer.get("provider_receive_state"),
            "providerCode": transfer.get("provider_code"),
            "providerReceiveId": transfer.get("provider_receive_id"),
            "providerProgress": transfer.get("provider_progress"),
            "providerMessage": transfer.get("provider_message"),
            "targetDir": transfer.get("target_dir"),
            "elapsedSeconds": elapsed,
            "nextCheckAt": transfer.get("provider_next_check_at") or task.get("next_run_at"),
            "lastReceiveCheckedAt": transfer.get("last_receive_checked_at"),
            "receiveCheckCount": int(transfer.get("receive_check_count") or 0),
            "unconfirmedChecks": int(transfer.get("provider_unconfirmed_checks") or 0),
            "sharedTransfer": related_count > 1,
            "relatedEpisodeCount": related_count,
            "shareUrl": transfer_url if transfer_type == "share" else None,
            "transferUrl": transfer_url,
            "accessCode": candidate.get("access_code") if transfer_type == "share" else None,
            "transferType": transfer_type,
            "transferLabel": candidate.get("transfer_label") or transfer_label(transfer_type),
            "linkCheckApplicable": transfer_type == "share",
            "resourceId": candidate.get("resource_id"),
            "canResubmit": (
                (
                    failure_code == "share_receive_rejected"
                    and transfer.get("provider_code") == "4200045"
                )
                or (
                    failure_code == "share_not_receivable"
                    and transfer.get("provider_code") == "4100018"
                )
                or failure_code
                in {
                    "access_code_invalid",
                    "share_invalid",
                    "share_expired",
                    "share_cancelled",
                }
            )
            and not (
                transfer.get("provider_receive_id")
                or transfer.get("provider_file_refs")
                or transfer.get("discovered_files")
                or submit_has_remote_fact
            ),
        }

    def item(
        self, task: Dict[str, Any], include_transfer: bool = False, *, delivery: object = _UNFETCHED
    ) -> Dict[str, Any]:
        pipeline_state = task["state"]
        legacy_disabled = str(task.get("completion_policy") or "").startswith("legacy_")
        function = self.function(task)
        # 「已由其他来源入库」也是走到头了。漏掉它，任务会因为既没有租约也没有
        # 下次运行时间而被算成「排队中」——一条永远不会开始的排队。
        delivery_held = (
            bool(task.get("delivery_hold_reason"))
            and task.get("completion_policy") not in {"legacy_emby", "legacy_dual"}
            and pipeline_state not in {"completed", "adopted", "cancelled"}
        )
        source_review = requires_episode_source_review(task)
        reservation_retry_blocked = source_review or DeliveryReservationService.requires_manual_reconciliation(task)
        if delivery_held:
            state = "waiting_user"
        elif pipeline_state in {"completed", "adopted"}:
            state = "succeeded"
        elif pipeline_state == "failed":
            state = "failed"
        elif pipeline_state == "cancelled":
            state = "cancelled"
        elif pipeline_state == "awaiting_selection":
            state = "waiting_user"
        elif pipeline_state == "waiting_resource":
            # 资源库一条候选都没匹配上，卡片上没有任何人能点的东西。说成
            # 「等待人工」是在催一件人做不了的事——见 PIPELINE_STATE_SQL。
            state = "waiting_resource"
        elif task.get("next_run_at"):
            state = "waiting_retry"
        elif task.get("lease_until") or pipeline_state in {
            "searching",
            "transferring",
            "organizing",
            "generating_strm",
            "awaiting_delivery",
        }:
            state = "running"
        else:
            state = "queued"
        current = PIPELINE_STAGE_INDEX.get(pipeline_state, 0)
        result = {
            "id": f"media:{task['id']}",
            "module": "media",
            "function": function,
            "functionLabel": FUNCTION_LABELS.get(function, function),
            "kind": "media_pipeline",
            "title": pipeline_title(task),
            "source": "subscription",
            "state": state,
            "stage": pipeline_state,
            "pipelineState": pipeline_state,
            "progress": {
                "type": "steps",
                "current": current,
                "total": 11,
                "unit": "阶段",
                "percent": min(100, round(current * 100 / 11)),
            },
            "createdAt": task["created_at"],
            "startedAt": task["created_at"],
            "updatedAt": task["updated_at"],
            "completedAt": task.get("completed_at"),
            "nextRunAt": task.get("next_run_at"),
            "canRetry": not legacy_disabled
            and (delivery_held or (bool(task.get("retryable")) and not reservation_retry_blocked)),
            "canCancel": not (delivery_held or source_review)
            and pipeline_state
            in {
                "pending_search",
                "waiting_resource",
                "awaiting_selection",
                "pending_transfer",
                "failed",
            },
            # 等待资源 means the catalog matched nothing at all, so there has
            # never been anything for 选源 to show there.
            "canSelectCandidate": can_select_task_candidate(task) and not reservation_retry_blocked,
            "cancelRequested": False,
            "error": (
                {
                    "code": task.get("failure_code"),
                    "message": task_failure_message(task.get("failure_code"), _safe(task.get("failure_detail"))),
                }
                if task.get("failure_code") or task.get("failure_detail")
                else None
            ),
            "domainTaskId": task["id"],
            "subscriptionId": task.get("subscription_id"),
            "season": task.get("season"),
            "episode": task.get("episode"),
        }
        presentation = None
        presentation_reason = None
        receipt_id = task.get("delivery_receipt_id")
        status_task = dict(task)
        if isinstance(receipt_id, str) and receipt_id:
            if delivery is _UNFETCHED:
                delivery = self.delivery_rows([task]).get((receipt_id, task["id"]))
            if isinstance(delivery, dict):
                value = dict(delivery)
                status_task["asset_delivered_at"] = value.pop("asset_delivered_at")
                presentation = value if value.get("state") else None
                try:
                    parsed = json.loads(value.get("result_json") or "{}")
                except (TypeError, ValueError):
                    parsed = {}
                presentation_reason = (
                    parsed.get("reason") if isinstance(parsed, dict) else None
                ) or value.get("last_error")
        result.update(
            task_status_fields(
                status_task,
                presentation=presentation,
                presentation_reason=(
                    presentation_reason if isinstance(presentation_reason, str) else None
                ),
            )
        )
        if delivery_held:
            # Existing failure rendering is intentionally reused by the list,
            # detail and notification cards.  The hold reason is not a failed
            # transfer, but it is the actionable explanation users need.
            result["error"] = {
                "code": result.get("deliveryHoldCode") or "delivery_maintenance_hold",
                "message": _safe(
                    result.get("deliveryHoldReason")
                    or task.get("failure_detail")
                    or "交付已暂停，维护完成后可恢复"
                ),
            }
        if include_transfer:
            transfer = self._transfer_summary(task)
            if transfer:
                result.update(transfer)
                if (
                    task.get("delivery_reservation_id")
                    and pipeline_state == "failed"
                    and task.get("failure_stage") == "transfer"
                ):
                    result["canRetry"] = bool(result.get("canResubmit"))
        if legacy_disabled and pipeline_state not in {"completed", "adopted", "cancelled"}:
            result.update(
                canRetry=False,
                canSelectCandidate=False,
                canResubmit=False,
                error={
                    "code": "historical_task",
                    "message": "历史任务仅供查阅，请通过当前订阅创建任务",
                },
            )
        if result.get("episodeHeld"):
            result.update(canRetry=False, canSelectCandidate=False, canResubmit=False)
        return result

    def detail(self, task_id: str) -> Dict[str, Any]:
        task = self.tasks.get_task(task_id)
        item = self.item(task, include_transfer=True)
        item.update(
            {
                "events": [
                    {
                        "id": event["id"],
                        "stage": event["stage"],
                        "fromState": event.get("from_state"),
                        "toState": event.get("to_state"),
                        "detail": _safe(event.get("detail")),
                        "shareUrl": event.get("shareUrl"),
                        "accessCode": event.get("accessCode"),
                        "resourceId": event.get("resourceId"),
                        "shareHash": event.get("shareHash"),
                        "createdAt": event["created_at"],
                    }
                    for event in self.tasks.progress_events(task_id)
                ],
                "children": [],
                "relatedTasks": [{
                    "type": "media_pipeline", "id": f"media:{task['replaces_task_id']}",
                    "title": "查看原转存记录", "relation": "original_transfer",
                }] if task.get("replaces_task_id") else [],
            }
        )
        return item

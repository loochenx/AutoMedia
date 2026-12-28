"""Media task projection over explicit local facts; no orchestration dependency."""

from __future__ import annotations
import sqlite3
from datetime import datetime
from typing import Any, Callable, Dict, Optional
from app.application.held_transfer import held_file_review
from app.application.delivery_reservation import DeliveryReservationService
from app.application.pipeline_delivery_context import frozen_episode_output
from app.contracts.task_status import (
    can_select_task_candidate, requires_episode_source_review, task_failure_message, task_status_fields,
)
from app.domain import transfer_label, transfer_type_for_url
from app.pipeline_store import PipelineStore, utcnow
from app.pipeline_store.resource_waits import resource_waits
from app.services.episode_gaps import searchable_tasks
from app.services.gap_activity import ACTIVE, episode_activity
from .transfer_observation import transfer_observation
from .constants import (
    CURRENT_DEMAND_SQL,
    FUNCTION_LABELS,
    PIPELINE_FUNCTIONS,
    PIPELINE_RUNNING_STATES,
    PIPELINE_STAGE_INDEX,
    STAGE_FUNCTIONS,
    _safe,
    pipeline_title,
)

_UNFETCHED = object()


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

    def __init__(self, conn: sqlite3.Connection, tasks: PipelineStore, *, automatic_search: Callable[[], bool] = lambda: True):
        self.automatic_search = automatic_search
        self.conn, self.tasks = conn, tasks

    def _delivery_times(self, tasks: list[dict]) -> dict[tuple[str, str], str]:
        receipts = sorted(
            {
                task["delivery_receipt_id"]
                for task in tasks
                if isinstance(task.get("delivery_receipt_id"), str) and task["delivery_receipt_id"]
            }
        )
        result: dict[tuple[str, str], str] = {}
        for offset in range(0, len(receipts), 400):
            group = receipts[offset : offset + 400]
            rows = self.conn.execute(
                f"""SELECT id, task_id, committed_at FROM asset_delivery_receipt
                    WHERE id IN ({",".join("?" for _ in group)})""",
                group,
            )
            for row in rows:
                result[(row["id"], row["task_id"])] = row["committed_at"]
        return result

    def items(self, tasks: list[dict]) -> list[dict]:
        delivery_times = self._delivery_times(tasks)
        waits = resource_waits(self.conn, tasks, automatic_search=self.automatic_search())
        return [
            self.item(
                task,
                delivered_at=delivery_times.get((str(task.get("delivery_receipt_id") or ""), str(task["id"]))),
                resource_wait=waits.get(task["id"]),
            )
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
        from app.application.acquisition import physical_root

        try:
            receive_directory = physical_root(self.conn, transfer)
        except (KeyError, TypeError, ValueError):
            receive_directory = None
        submitted_at = transfer.get("submitted_at")
        elapsed = None
        # An old transfer can be attached for verification or already be terminal
        # while the episode itself is missing. Its stored provider status is then
        # evidence of a past observation, not a live provider clock.
        historical = (task.get("state") in {"failed", "completed", "adopted", "cancelled"}
                      or bool(task.get("delivery_hold_reason"))
                      or transfer.get("state") in {"completed", "failed", "cancelled", "timed_out"})
        if submitted_at and not historical:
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
        phase = transfer_observation(
            state=transfer.get("state"), phase=transfer.get("receive_phase"),
            prepared=bool(submitted_at), provider_state=transfer.get("provider_receive_state"),
            saved_result=provider_result, transfer_failure=failure_code,
            task_state=task.get("state"), task_failure=task.get("failure_code"),
        )
        transfer_type = candidate.get("transfer_type") or transfer_type_for_url(
            candidate.get("url") or ""
        )
        # Use the same exact-request local observation as the episode read model.
        # Never promote task state, ownership, or delivery based on a provider result.
        from app.application.transfer_observations import confirmed_local
        confirmed = confirmed_local(self.conn, task["id"]) if task.get("cloud_drive_id") else None
        terminal = bool(confirmed and confirmed[0] in {"completed", "failed"})
        transfer_url = candidate.get("transfer_url") or candidate.get("url")
        return {
            "transferState": phase,
            "providerState": confirmed[0] if confirmed else transfer.get("provider_receive_state"),
            "providerCode": None if confirmed else transfer.get("provider_code"),
            "providerReceiveId": transfer.get("provider_receive_id"),
            "providerProgress": None if confirmed else transfer.get("provider_progress"),
            "providerMessage": None if confirmed else transfer.get("provider_message"),
            "targetDir": transfer.get("target_dir"),
            "receiveDirectory": receive_directory,
            "historicalTransfer": historical,
            "elapsedSeconds": None if terminal else elapsed,
            "nextCheckAt": None if historical or terminal else transfer.get("provider_next_check_at") or task.get("next_run_at"),
            "lastReceiveCheckedAt": confirmed[1] if confirmed else transfer.get("last_checked_at") or transfer.get("last_receive_checked_at"),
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
                    "share_preflight_failed",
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
        self, task: Dict[str, Any], include_transfer: bool = False, *,
        delivered_at: object = _UNFETCHED, resource_wait: object = _UNFETCHED,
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
        episode_held = (
            bool(task.get("episode_hold_reason"))
            and pipeline_state not in {"completed", "adopted", "cancelled"}
        )
        source_review = requires_episode_source_review(task)
        reservation_retry_blocked = source_review or DeliveryReservationService.requires_manual_reconciliation(task)
        if resource_wait is _UNFETCHED:
            resource_wait = resource_waits(self.conn, [task], automatic_search=self.automatic_search()).get(task["id"])
        if delivery_held:
            state = "waiting_user"
        elif episode_held:
            state = "waiting_resource"
        elif pipeline_state in {"completed", "adopted"}:
            state = "succeeded"
        elif pipeline_state == "failed":
            state = "failed"
        elif pipeline_state == "cancelled":
            state = "cancelled"
        elif pipeline_state == "awaiting_selection":
            state = "waiting_user"
        elif pipeline_state == "waiting_resource":
            numbering_review = isinstance(resource_wait, dict) and resource_wait.get("reason") == "source_numbering"
            state = "waiting_user" if numbering_review else "waiting_resource"
        # Active stages schedule their next poll without entering retry backoff.
        # Keep this precedence aligned with PIPELINE_STATE_SQL.
        elif task.get("lease_until") or pipeline_state in PIPELINE_RUNNING_STATES:
            state = "running"
        elif task.get("next_run_at"):
            state = "waiting_retry"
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
        receipt_id = task.get("delivery_receipt_id")
        if delivered_at is _UNFETCHED and isinstance(receipt_id, str) and receipt_id:
            delivered_at = self._delivery_times([task]).get((receipt_id, task["id"]))
        result.update(task_status_fields({**task, "asset_delivered_at": delivered_at}))
        if resource_wait:
            result["resourceWait"] = resource_wait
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
        if held_file_review(task):
            result["canReviewHeldTransfer"] = True
            result["canRetry"] = False
            result["error"]["message"] = "旧任务的目录绑定已变，请核对原转存后换源"
        reason = task.get("watch_reason")
        if include_transfer or reason:
            from app.application.subscription_attention import watch_reasons
            reason = reason or watch_reasons(self.conn, [task["id"]]).get(task["id"])
            if reason == "no_selectable_source":
                result.update(watchReason=reason, canSelectCandidate=False)
                current_demand = task.get("current_demand")
                if current_demand is None:
                    current_demand = self.conn.execute(
                        f"SELECT task.subscription_id IS NULL OR ({CURRENT_DEMAND_SQL}) FROM pipeline_task task WHERE task.id=?",
                        (task["id"],),
                    ).fetchone()[0]
                if current_demand:
                    result["state"] = "waiting_resource"
            elif reason:
                result.update(watchReason=reason, canCancel=False, canRetry=False)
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
        if reason in {"record", "incomplete_history"} and task.get("failure_code") == "identity_prior_acquisition_requires_reconciliation":
            # Display enrichment (including transfer summary) cannot confer a retry.
            result.update(canRetry=False, canCancel=False, canSelectCandidate=False, canResubmit=False)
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
        transfer_id = task.get("transfer_job_id")
        item["episodeWork"] = episode_activity(self.conn, {task_id: transfer_id}).get(task_id)
        if task["media_kind"] == "tv" and task["state"] in ("waiting_resource", "pending_search"):
            work = item["episodeWork"]
            item["canSearchGap"] = not (work and work["state"] in ACTIVE) and bool(
                searchable_tasks(self.conn, [task_id]),
            )
        if transfer_id:
            outcome = self.conn.execute(
                """SELECT o.reason FROM transfer_file_review_outcome o
                   JOIN transfer_job j ON j.id=o.transfer_job_id AND j.updated_at=o.transfer_version
                   WHERE o.transfer_job_id=?""", (transfer_id,),
            ).fetchone()
            if outcome:
                item["episodeReviewResult"] = _safe(outcome["reason"])
        if (output := frozen_episode_output(task)) is not None:
            item["episodeOutput"] = output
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

"""``pipeline_task`` 转存阶段的实现：从分享/离线链接提交到 115，一路盯到文件
落进临时目录、确认转存成功或失败。``PipelineEngine`` 只留一层转发，真正的状态
判断和 115 交互都在这个模块里。
"""

import logging
import json
import os
from app.retry_after import bounded_seconds, not_before
from app.repositories import write_transaction
from app.application import acquisition
from app.application.transfer_evidence import normalized_receipt, receipt, target_conflict
from app.pipeline_store.common import TransferAlreadySubmittedError
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Any, Dict, List, NamedTuple, Optional, Tuple
from uuid import NAMESPACE_URL, uuid5

from app.application.delivery_reservation import (
    DeliveryReservationError,
    DeliveryReservationService,
)
from app.application.pipeline_delivery_context import DeliveryContextError
from app.application.transfer_recovery import replacement_target_present
from app.contracts.delivery_reservation import ReservationRequest

from app.domain import (
    TaskState,
    normalize_title,
    resource_access_code,
    resource_share_hash,
    resource_url_hash,
    transfer_type_for_url,
)
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.resource_catalog import PERMANENT_SHARE_CODES, ResourceCatalog
from app.services.notify import season_line
from app.services.organizer import VIDEO_EXTENSIONS
from app.services.episode_eligibility import EpisodeEligibility
from app.services.library_inventory import InventoryUnavailable
from app.services.candidate_evidence import require_candidate_evidence
from app.services.resource_parsing import progress_only_episode
from app.services.replacement_sources import replaced_source_keys, replacement_source_key, single_share_match
from app.services.bounded_transfer_status import account_key
from app.services.pan115 import (
    CloudFile,
    Pan115AccessCodeError,
    Pan115Client,
    Pan115OfflineRejectedError,
    Pan115ShareInvalidError,
    Pan115ShareNotReceivableError,
    Pan115ShareReceiveRejectedError,
    Pan115ShareUncertainError,
)
import httpx
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115TransientError, Pan115PermanentError, safe_error_text
from app.services.pansou import PansouSearchError
from app.services.transfer_dependencies import TransferDependencies


logger = logging.getLogger("pipeline")

TRANSFER_CONFIRMATION_DEADLINE_SECONDS = 90 * 60
TRANSFER_UNCONFIRMED_MAX_CHECKS = 3
TRANSFER_UNCONFIRMED_WINDOW_SECONDS = 10 * 60
# Backstop for a provider that keeps answering "pending" forever.  The
# confirmation loop re-checks every 120 seconds while it is still waiting for
# files to appear, so this bounds a single transfer to roughly the same wall
# clock as the deadline above.
TRANSFER_RECEIVE_MAX_CHECKS = 45
# 转存确认有两种节奏。文件还没出现时慢一点没关系：115 在后台写，催也催不快,
# 而这一段要一直跑到 deadline，间隔短了只是白发请求。文件一出现，剩下的就只
# 是「确认它不再变」——这几轮是实打实压在「这一集什么时候能看」上的，所以收
# 紧到 30 秒。列目录走 Pan115RequestCoordinator，后台读的最小间隔是 1 秒，30
# 秒一轮远在预算内。
TRANSFER_DISCOVERY_POLL_SECONDS = 120
TRANSFER_STABILITY_POLL_SECONDS = 30


def schedule_invalid_share_retry(store: PipelineStore, task: Dict[str, Any], detail: str) -> None:
    current = store.get_task(task["id"])
    if current.get("delivery_reservation_id") or current["state"] == TaskState.TRANSFERRING.value:
        transfer = store.get_transfer(current["transfer_job_id"])
        if transfer["state"] != "failed":
            raise ValueError("转存结果尚未确定，无法换源")
        store.fail(
            task["id"],
            "transfer",
            transfer.get("failure_code") or "share_unavailable",
            detail,
            True,
            TaskState.PENDING_SEARCH,
        )
        return
    store.transition(
        task["id"],
        TaskState.PENDING_SEARCH,
        "transfer",
        f"分享资源不可用，已排除该链接；30 分钟后重新搜索：{detail}",
        {"selected_candidate_id": None},
        utcnow() + timedelta(minutes=30),
    )


class TempSnapshot(NamedTuple):
    """一次临时目录巡查的结果。

    ``truncated`` 是这个类型存在的全部理由：目录展开有上限，走到上限就停，
    而停下来和「这个包里就这些文件」在返回值上原本一模一样。
    """

    files: List[Dict[str, Any]]
    truncated: bool
    directories: Optional[Dict[str, str]] = None


class TransferStage:
    """转存阶段仅使用显式能力；配置按需读取，支持异步操作期间重载。"""

    def __init__(self, dependencies: TransferDependencies) -> None:
        self.dependencies = dependencies
        self.conn = dependencies.conn

    @property
    def store(self) -> PipelineStore:
        return self.dependencies.store

    @property
    def resources(self) -> ResourceCatalog:
        return self.dependencies.resources

    @property
    def config(self) -> Any:
        return self.dependencies.get_config()

    def _delivery_context(self, task: Dict[str, Any]) -> Any:
        resolver = self.dependencies.delivery_context
        if resolver is None:
            raise DeliveryContextError("asset_delivery_context_unavailable")
        context = resolver(task)
        if context is None:
            raise DeliveryContextError("delivery_context_invalid")
        return context

    @staticmethod
    def _context_text(context: Any, name: str) -> str:
        return str(getattr(context, name, None) or "").strip()

    @staticmethod
    def _context_int(context: Any, name: str) -> int:
        value = getattr(context, name, None)
        if value is None or isinstance(value, bool):
            raise ValueError(f"asset_delivery_{name}_invalid")
        return int(value)

    def _reserved_target_dir(self, task: Dict[str, Any], context: Any) -> str:
        target = self._context_text(context, "transfer_target_dir")
        if not target:
            raise ValueError("asset_delivery_transfer_target_missing")
        return target.rstrip("/")

    def _revalidate_delivery_context(
        self,
        task: Dict[str, Any],
        expected: Any,
    ) -> Any:
        """Re-read every frozen provider boundary after the last read await."""
        current = self._delivery_context(self.store.get_task(task["id"]))
        if current is None:
            raise DeliveryContextError("delivery_context_invalid")
        fields = (
            "root_id",
            "binding_version",
            "drive_id",
            "temp_root",
            "transfer_target_dir",
            "local_root",
            "cloud_root",
            "version_intent",
        )
        if any(getattr(current, field, None) != getattr(expected, field, None) for field in fields):
            raise DeliveryContextError("delivery_context_changed")
        return current

    def _hold_delivery_context(
        self,
        task: Dict[str, Any],
        error: DeliveryContextError,
    ) -> None:
        """Keep the precise stage and machine-readable frozen-boundary reason."""
        self.store.hold_delivery_task(task["id"], error.code)

    def _fail_reserved_task(self, task: Dict[str, Any], code: str, detail: str) -> None:
        current = self.store.get_task(task["id"])
        if current.get("delivery_hold_reason"):
            return
        if current["state"] in {
            TaskState.PENDING_TRANSFER.value,
            TaskState.TRANSFERRING.value,
        }:
            self.store.fail(
                task["id"],
                "transfer",
                code,
                detail,
                False,
                TaskState.PENDING_TRANSFER,
            )

    def _link_reserved_transfer(
        self,
        task: Dict[str, Any],
        transfer_id: str,
    ) -> Dict[str, Any]:
        transfer = self.store.get_transfer(transfer_id)
        prior = self.conn.execute(
            "SELECT transfer_job_id FROM transfer_job_task WHERE task_id=?",
            (task["id"],),
        ).fetchone()
        if prior is not None and prior["transfer_job_id"] != transfer_id:
            raise ValueError("reservation_task_transfer_conflict")
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO transfer_job_task(transfer_job_id,task_id) VALUES (?,?)",
                (transfer_id, task["id"]),
            )
            self.conn.execute(
                """UPDATE pipeline_task
                   SET transfer_job_id=?,cloud_drive_id=?,updated_at=? WHERE id=?""",
                (transfer_id, transfer["drive_id"], iso(), task["id"]),
            )
        return transfer

    def _has_legacy_transfer_claim(self, transfer_id: str, task_id: str) -> bool:
        transfer = self.store.get_transfer(transfer_id)
        if transfer["state"] in {"completed", "failed", "cancelled"}:
            return False
        return (
            self.conn.execute(
                """SELECT 1 FROM transfer_job_task link
               JOIN pipeline_task task ON task.id=link.task_id
               WHERE link.transfer_job_id=? AND task.id<>?
                 AND task.completion_policy<>'asset_delivery_v1' LIMIT 1""",
                (transfer_id, task_id),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _reservation_callback_id(
        reservation_id: str,
        transfer_id: str,
        outcome: str,
    ) -> str:
        return str(
            uuid5(
                NAMESPACE_URL,
                f"mediaauto:delivery-reservation:{reservation_id}:{transfer_id}:{outcome}",
            )
        )

    def _sync_reservation_outcome(self, task_id: str) -> None:
        """Project the existing transfer fact into B2 without changing it."""
        try:
            task = self.store.get_task(task_id)
            reservation_id = str(task.get("delivery_reservation_id") or "").strip()
            transfer_id = str(task.get("transfer_job_id") or "").strip()
            if not reservation_id or not transfer_id:
                return
            transfer = self.store.get_transfer(transfer_id)
            state = str(transfer.get("state") or "")
            if state == "completed" and transfer.get("receive_phase") == "completed":
                outcome = "completed"
            elif state in {"failed", "cancelled"}:
                reservation = DeliveryReservationService(self.conn).get(reservation_id)
                if reservation.submit_attempt_count == 0:
                    return
                outcome = "failed"
            elif state == "transferring":
                outcome = "accepted"
            elif state == "submitting":
                # The one-shot permit is durable before provider I/O.  A
                # crash in this state has an unknown remote effect and must
                # stay reconcile-only rather than claim provider acceptance.
                outcome = "uncertain"
            elif state == "pending":
                reservation = DeliveryReservationService(self.conn).get(reservation_id)
                if reservation.submit_attempt_count == 0:
                    return
                outcome = "uncertain"
            else:
                return
            DeliveryReservationService(self.conn).record_outcome(
                reservation_id,
                transfer_id,
                self._reservation_callback_id(reservation_id, transfer_id, outcome),
                outcome,
            )
        except (DeliveryReservationError, KeyError, ValueError):
            # Authorization is already one-way.  A projection failure leaves
            # the reservation in reconcile_required, which is the safe state;
            # never mask the transfer stage's original result from the worker.
            logger.exception("转存预留结果回写失败：%s", task_id)

    def _record_preflight_reservation_failure(self, task_id: str) -> None:
        try:
            task = self.store.get_task(task_id)
            reservation_id = str(task.get("delivery_reservation_id") or "").strip()
            transfer_id = str(task.get("transfer_job_id") or "").strip()
            if not reservation_id or not transfer_id:
                return
            DeliveryReservationService(self.conn).record_preflight_failure(
                reservation_id, transfer_id,
            )
        except (DeliveryReservationError, KeyError, ValueError):
            logger.exception("转存预检失败回写预留状态失败：%s", task_id)

    @staticmethod
    def _transfer_terms(url: Optional[str]) -> Tuple[str, str]:
        """Return user-facing action and completion terms for a resource URL."""
        if transfer_type_for_url(url or "") in {"ed2k", "magnet"}:
            return "115 离线下载", "下载"
        return "转存分享资源", "转存"

    # 一个季包分享由一条转存记录承载，所以一集失败，同组其余几集都会走到
    # 这里读它的结果。以前四种失败共用一句「115 已提示存在原转存」——只有
    # duplicate_unresolved 真是那个意思，其余三种是替兄弟任务转述了一句 115
    # 从没说过的话，把人引向根本不存在的原转存。
    SHARED_TRANSFER_NOTES = {
        "duplicate_unresolved": "115 已提示存在原转存，但未找到记录或文件；请先在 115 核对接收记录和目标目录",
        "share_receive_rejected": "115 拒绝了同一分享的转存请求，未判定分享失效；可从转存阶段重新提交",
        "share_unavailable_uncertain": "同一分享的转存结果未确认，未重复请求 115；请先核对接收记录和目标目录",
        "provider_unconfirmed": "115 未确认同一分享的转存结果，未重复请求；请先核对接收记录和目标目录",
        # 一批任务选中同一个包时，第一集问出的这句拒绝就是整批的答案。十集各问
        # 一遍只会烧掉十次写请求和对应的风控预算，换回十句一模一样的话。
        "share_not_receivable": "115 刚拒绝转存同一分享里的文件，未重复请求；重新检索时会优先换源",
    }

    # 上面几种失败都停在「待转存」等人重新提交，只有这一种已经有了结论：
    # 换个来源。让转述它的兄弟任务也停在换源那一步，别停在原地重试。
    SHARED_TRANSFER_RESUME = {
        "share_not_receivable": TaskState.PENDING_SEARCH,
    }

    async def _submit_transfer(self, task: Dict[str, Any]) -> None:
        """Submit with frozen context and a one-shot durable reservation."""
        context = self._delivery_context(task)
        try:
            await self._submit_transfer_impl(task, context)
        finally:
            self._sync_reservation_outcome(task["id"])

    async def _checked_candidate(
        self, task: Dict[str, Any], delivery_context: Any | None
    ) -> Dict[str, Any] | None:
        from app.services.episode_eligibility import subscription_wants_task

        if not subscription_wants_task(self.conn, task["id"]):
            self.store.release(task["id"])
            return None
        if not EpisodeEligibility(self.conn).allow(self.store.get_task(task["id"]), owned=True):
            return None
        if not self._context_text(delivery_context, "temp_root"):
            self._fail_reserved_task(
                task, "reservation_temp_root_missing", "任务冻结的 115 临时目录缺失，已停止转存"
            )
            return None
        candidate = self.store.selected_candidate(task["id"])
        if not candidate:
            self.store.fail(
                task["id"],
                "transfer",
                "candidate_missing",
                "未选择资源",
                True,
                TaskState.PENDING_SEARCH,
            )
            return None
        predecessor = task.get("replaces_task_id")
        if predecessor and replacement_source_key(candidate["transfer_url"]) in replaced_source_keys(self.conn, predecessor):
            self.store.fail(
                task["id"], "transfer", "replacement_source_reused",
                "这条来源已用于本集的原转存，请重新检索其他来源", True, TaskState.PENDING_SEARCH,
            )
            return None
        if predecessor and not self._replacement_target_missing(task, delivery_context):
            return None
        transfer_type = transfer_type_for_url(candidate["transfer_url"])
        if not require_candidate_evidence(self.store, task, candidate):
            return None
        health = (
            None
            if transfer_type in {"ed2k", "magnet"}
            else self.store.active_link_health(candidate["transfer_url"])
        )
        forced = task.get("forced_candidate_id") == candidate["id"]
        if not forced and transfer_type == "share":
            if health is None:
                try:
                    checked_candidate = {
                        **candidate,
                        "_access_code": resource_access_code(candidate["transfer_url"]),
                    }
                    checks = await self.dependencies.check_links([checked_candidate])
                    health = checks.get(resource_url_hash(candidate["transfer_url"]))
                except PansouSearchError as exc:
                    delay = bounded_seconds(exc.retry_after)
                    # The existing 30-minute quiet period is a floor, not
                    # permission to recheck before a provider's longer wait.
                    retry_at = iso(not_before(utcnow(), max(1800, delay))) if delay else None
                    self._delay_link_recheck(task, "PanSou 链接检测暂时不可用", retry_at)
                    return None
            if health and health.get("state") == "bad":
                alternatives = [
                    item
                    for item in self.store.candidates(task["id"], internal=True)
                    if item["id"] != candidate["id"]
                ]
                if alternatives:
                    self.store.transition(
                        task["id"],
                        TaskState.PENDING_SEARCH,
                        "link_check",
                        "所选分享链接已失效，另有候选，重新检索换一条",
                        {"selected_candidate_id": None, "forced_candidate_id": None},
                        utcnow(),
                    )
                else:
                    self._schedule_search_after_link_expiry(task, health)
                return None
            access_code = resource_access_code(candidate["transfer_url"])
            locked_with_code = bool(health and health.get("state") == "locked" and access_code)
            if (
                health
                and health.get("state") in {"locked", "uncertain", "unsupported"}
                and (not locked_with_code)
            ):
                self._delay_link_recheck(
                    task, health.get("summary") or "分享链接状态未确定", health.get("expires_at")
                )
                return None
        return candidate

    async def _submit_transfer_impl(
        self, task: Dict[str, Any], delivery_context: Any | None
    ) -> None:
        candidate = await self._checked_candidate(task, delivery_context)
        if candidate is None:
            return
        predecessor = task.get("replaces_task_id")
        transfer_type = transfer_type_for_url(candidate["transfer_url"])
        drive_id = self._context_text(delivery_context, "drive_id")
        if not drive_id:
            self._fail_reserved_task(
                task, "reservation_drive_missing", "任务冻结的 115 云盘缺失，已停止转存"
            )
            return
        drive, client = self.dependencies.drive(drive_id)
        target_dir = self._reserved_target_dir(task, delivery_context)
        try:
            delivery_context = self._revalidate_delivery_context(task, delivery_context)
            target_dir = self._reserved_target_dir(task, delivery_context)
        except DeliveryContextError as exc:
            self._hold_delivery_context(task, exc)
            return
        except (TypeError, ValueError) as exc:
            self._fail_reserved_task(task, str(exc), "任务冻结配置已变化，未请求 115")
            return
        reuse_pin = None
        reuse_transfer_id: str | None
        if task['media_kind'] == 'tv':
            from app.services.episode_identity.confirmed_pack import pinned_pack
            from app.services.episode_identity.execution_files import completed_identity_transfer, strictly_reusable_pack
            reuse_pin = (pinned_pack(self.conn, task) or {}).get("reuse")
            if reuse_pin is not None:
                from app.services.filesystem_catalog.query import CatalogQuery
                try:
                    with CatalogQuery(self.conn).snapshot():
                        verified = strictly_reusable_pack(
                            self.conn, task, resource_share_hash(candidate["transfer_url"]), drive["id"], target_dir,
                        )
                except (KeyError, TypeError, ValueError):
                    verified = None
                if verified is None or verified != (reuse_pin.get("id"), reuse_pin.get("version")):
                    self._fail_reserved_task(task, "reuse_evidence_changed", "原转存文件证据已变化，未发起 115 转存")
                    return
                reuse_completed, reuse_transfer_id = True, verified[0]
            else:
                reuse_completed,reuse_transfer_id=await completed_identity_transfer(self.conn,task['id'],candidate['transfer_url'],drive['id'],target_dir)
        else:
            reuse_completed, reuse_transfer_id = self._completed_transfer_answers(
                task, candidate["transfer_url"], drive["id"], target_dir=target_dir
            )
        # A progress headline can describe a single newly posted file. Verify
        # its original name before reserving a fresh replacement share.
        checked_file_id = None
        check_progress = bool(predecessor and transfer_type == "share"
                              and progress_only_episode(candidate["title"]) is not None)
        if (check_progress and reuse_transfer_id is None
                and not task.get("transfer_job_id") and not task.get("delivery_reservation_id")):
            try:
                listing = await client.walk_share(candidate["transfer_url"], max_directories=1)
            except (Pan115CircuitOpenError, Pan115TransientError, httpx.TransportError) as exc:
                self.store.release(task["id"], not_before(utcnow(), max(30, getattr(exc, "retry_after", None) or 0)))
                return
            except (Pan115AccessCodeError, Pan115ShareUncertainError, Pan115ShareInvalidError):
                listing = {}
            current = self.store.get_task(task["id"])
            if (current["state"] != TaskState.PENDING_TRANSFER.value or current.get("delivery_hold_reason")
                    or current.get("selected_candidate_id") != candidate["id"]):
                return
            checked_file_id = single_share_match(self.conn, current, candidate, listing)
            if not checked_file_id:
                self.store.fail(task["id"], "transfer", "season_unknown",
                                "分享清单无法确认是本集单集，未转存，请选择其他来源", True, TaskState.PENDING_SEARCH)
                return
        reservation_decision = None
        try:
            proof = None
            if task['media_kind'] == 'tv':
                from app.services.episode_identity.candidates import candidate_proof
                with self.conn:
                    self.conn.execute('BEGIN')
                    proof = candidate_proof(self.conn, self.store.get_task(task['id']), candidate)
            reservation_decision = DeliveryReservationService(self.conn).reserve(
                ReservationRequest(
                    task_id=task["id"],
                    root_id=self._context_text(delivery_context, "root_id"),
                    binding_version=self._context_int(delivery_context, "binding_version"),
                    drive_id=drive["id"],
                    media_kind=str(task["media_kind"]),
                    tmdb_id=int(task["tmdb_id"]),
                    season=int(task["season"])
                    if task.get("media_kind") == "tv" and task.get("season") is not None
                    else None,
                    episode=int(task["episode"])
                    if task.get("media_kind") == "tv" and task.get("episode") is not None
                    else None,
                    source_sha256=resource_share_hash(candidate["transfer_url"]),
                    version_intent=f"explicit:{predecessor}" if predecessor else (
                        self._context_text(delivery_context, "version_intent") or "default"
                    ),
                ),
                identity_proof=proof,
            )
        except (DeliveryReservationError, TypeError, ValueError) as exc:
            code = getattr(exc, "code", "reservation_context_invalid")
            self._fail_reserved_task(task, str(code), "转存预留校验失败，已停止自动提交")
            return
        if reservation_decision is not None and reservation_decision.reservation.transfer_job_id:
            if reuse_pin is not None and reservation_decision.reservation.transfer_job_id != reuse_transfer_id:
                self._fail_reserved_task(task, "reuse_binding_conflict", "预留绑定了另一笔转存，未请求 115")
                return
            transfer = self._link_reserved_transfer(
                task, reservation_decision.reservation.transfer_job_id
            )
            if reservation_decision.action in {
                "recover_required",
                "manual_review",
                "no_active_claims",
            }:
                self._fail_reserved_task(
                    task,
                    "reservation_reconciliation_required",
                    "原转存需要人工核对，未重复请求 115",
                )
                return
        elif reservation_decision is not None and reservation_decision.action != "create_transfer":
            self.store.release(task["id"], utcnow() + timedelta(seconds=30))
            return
        else:
            if reuse_pin is not None:
                assert reuse_transfer_id is not None  # Verified above. No creation path for reuse-only.
                transfer = self._link_reserved_transfer(task, reuse_transfer_id)
            else:
                try:
                    transfer = self.store.find_or_create_transfer(
                        task["id"],
                        candidate["transfer_url"],
                        drive["id"],
                        target_dir,
                        reuse_unconfirmed_failure=False,
                        reuse_completed=reuse_completed,
                        reuse_transfer_id=reuse_transfer_id,
                        exclude_transfer_id=task.get("retry_transfer_id"),
                    )
                except TransferAlreadySubmittedError as exc:
                    self._fail_reserved_task(task, "reservation_reconciliation_required", str(exc))
                    return
            if reservation_decision is not None:
                if self._has_legacy_transfer_claim(transfer["id"], task["id"]):
                    self._fail_reserved_task(
                        task,
                        "reservation_legacy_transfer_conflict",
                        "原转存仍由旧任务占用，已停止新策略自动提交",
                    )
                    return
                try:
                    reservation_decision = DeliveryReservationService(self.conn).bind_transfer(
                        reservation_decision.reservation.id, task["id"], transfer["id"]
                    )
                except DeliveryReservationError as exc:
                    self._fail_reserved_task(task, exc.code, "转存记录绑定失败，已停止自动提交")
                    return
        if reuse_pin is not None and (
            transfer["id"] != reuse_pin["id"] or transfer["updated_at"] != reuse_pin["version"]
            or transfer["state"] != "completed" or transfer.get("receive_phase") != "completed"
        ):
            self._fail_reserved_task(task, "reuse_evidence_changed", "原转存结果已变化，未发起 115 转存")
            return
        self.store.set_fields(task["id"], retry_transfer_id=None)
        if transfer["state"] == "failed":
            if transfer.get("failure_code") in self.SHARED_TRANSFER_NOTES:
                shared_code = str(transfer["failure_code"])
                shared_retryable = (
                    (
                        shared_code == "share_receive_rejected"
                        and transfer.get("provider_code") == "4200045"
                    )
                    or (
                        shared_code == "share_not_receivable"
                        and transfer.get("provider_code") == "4100018"
                    )
                ) and not (
                    transfer.get("provider_receive_id")
                    or transfer.get("provider_file_refs")
                    or transfer.get("discovered_files")
                )
                self.store.fail(
                    task["id"],
                    "transfer",
                    shared_code,
                    self.SHARED_TRANSFER_NOTES[shared_code],
                    shared_retryable,
                    self.SHARED_TRANSFER_RESUME.get(shared_code, TaskState.PENDING_TRANSFER),
                )
                return
            schedule_invalid_share_retry(
                self.store, task, "该资源已由同批任务确认不可用，未再次请求 115"
            )
            return
        if transfer["state"] == "pending":
            target_dir = str(transfer.get("target_dir") or "").strip()
            # 建目录、读取分享文件和目标目录基线都在取得提交许可前完成。
            # 许可一旦消费，这条转存就只许核对、不许再自动提交；以前这些请求
            # 排在许可之后，于是一次读超时或者熔断就能把一条什么都没提交的任务
            # 送进「需人工核对」。只有即将拿到许可的所有者才做：等待别人提交的
            # 任务仍然一次 115 都不碰。从基线到真正提交之间没有别的 await，
            # 基线并不会因为提前而变旧。
            baseline: Optional[TempSnapshot] = None
            cid = None
            preflight_selection = tuple(transfer.get("selected_file_ids") or ())
            file_ids = list(preflight_selection) or None
            if reservation_decision is None or reservation_decision.action == "authorize_submit":
                if not require_candidate_evidence(self.store, self.store.get_task(task["id"]), candidate):
                    return
                if not EpisodeEligibility(self.conn).allow(self.store.get_task(task["id"]), owned=True):
                    return
                try:
                    if os.getenv("AUTOMEDIA_PAUSE_ACQUISITION") == "1":
                        self.store.release(task["id"],utcnow()+timedelta(minutes=5))
                        return
                    physical_dir = target_dir
                    expected = []
                    if hasattr(client, "list_bound_directory"):
                        if transfer_type_for_url(candidate["transfer_url"]) == "share":
                            manifest = await client.walk_share(candidate["transfer_url"],names_work=lambda _:True)
                            rows = manifest["files"]
                            if file_ids:
                                rows = [row for row in rows if row["fileId"] in file_ids]
                            if not manifest.get("truncated") and rows and all(row["size"]>0 for row in rows):
                                expected = [(row["name"],row["size"]) for row in rows]
                        physical_dir,cid = await acquisition.bind_empty(self.conn,client,transfer,expected)
                    else:
                        cid = await client.ensure_dir_id(target_dir)
                    if not file_ids and transfer_type_for_url(candidate["transfer_url"]) == "share":
                        if check_progress and not checked_file_id:
                            # A restarted or deferred reservation has no in-memory preflight.
                            listing = await client.walk_share(candidate["transfer_url"], max_directories=1)
                            checked_file_id = single_share_match(self.conn, task, candidate, listing)
                        file_ids = await client.share_root_file_ids(candidate["transfer_url"])
                        if check_progress and (not checked_file_id or file_ids != [checked_file_id]):
                            raise Pan115ShareUncertainError("分享文件已变化，未提交转存")
                    baseline = TempSnapshot([],False,{}) if physical_dir!=target_dir else await self._snapshot_temp(client, target_dir)
                except (Pan115CircuitOpenError, Pan115TransientError, httpx.TransportError) as exc:
                    delay = max(30, getattr(exc, "retry_after", None) or 0)
                    self.store.release(task["id"], not_before(utcnow(), delay))
                    return
                except Pan115ShareInvalidError as exc:
                    self.store.update_transfer(transfer["id"], state="failed", failure_code=exc.code)
                    await self._retire_share_if_corroborated(candidate, exc.code, str(exc))
                    schedule_invalid_share_retry(self.store, task, str(exc))
                    self._record_preflight_reservation_failure(task["id"])
                    return
                except Pan115AccessCodeError as exc:
                    self._fail_access_code(task, transfer, candidate, exc)
                    self._record_preflight_reservation_failure(task["id"])
                    return
                except Pan115ShareUncertainError as exc:
                    detail = safe_error_text(exc)
                    self.store.update_transfer(
                        transfer["id"],
                        state="failed",
                        failure_code="share_preflight_failed",
                        receive_phase="failed",
                        provider_message=detail,
                        provider_terminal_at=iso(),
                    )
                    self.store.fail(task["id"], "transfer", "share_preflight_failed",
                                    detail, True, TaskState.PENDING_SEARCH)
                    self._record_preflight_reservation_failure(task["id"])
                    return
                current = self.store.get_task(task["id"])
                if current["state"] == TaskState.CANCELLED.value or current.get("delivery_hold_reason"):
                    return
                try:
                    delivery_context = self._revalidate_delivery_context(task, delivery_context)
                except DeliveryContextError as exc:
                    self._hold_delivery_context(task, exc)
                    return
                except (TypeError, ValueError) as exc:
                    self._fail_reserved_task(task, str(exc), "转存提交前任务冻结配置已变化，未请求 115")
                    return
                if not require_candidate_evidence(self.store, current, candidate):
                    return
                if not EpisodeEligibility(self.conn).allow(current, owned=True):
                    return
                if predecessor and not self._replacement_target_missing(current, delivery_context):
                    return
            if reservation_decision is not None:
                action = reservation_decision.action
                if action == "authorize_submit":
                    try:
                        reservation_decision = DeliveryReservationService(
                            self.conn
                        ).authorize_submit(
                            reservation_decision.reservation.id,
                            task["id"],
                            f"pipeline-{task['id']}",
                            lease_until=utcnow() + timedelta(minutes=5),
                        )
                        action = reservation_decision.action
                    except DeliveryReservationError as exc:
                        if exc.code == "reservation_demand_changed":
                            self.store.release(task["id"])
                            return
                        if exc.code == "identity_equivalent_reservation_requires_reconciliation":
                            detail = "同一集的其他编号已有转存记录，请先核对原任务；未再次请求 115"
                        elif exc.code == "identity_prior_acquisition_requires_reconciliation":
                            detail = "同一 115 来源已有重叠的转存，请先核对原结果"
                        else:
                            detail = "转存提交授权失败，已停止自动提交"
                        self._fail_reserved_task(task, exc.code, detail)
                        return
                if action != "submit_once":
                    if action in {"wait_owner", "wait_shared_transfer"}:
                        self.store.release(task["id"], utcnow() + timedelta(seconds=30))
                    else:
                        self._fail_reserved_task(
                            task,
                            "reservation_reconciliation_required",
                            "原转存需要人工核对，未重复请求 115",
                        )
                    return
            if baseline is None:
                # 走到这里而没有基线，说明许可不是按上面预期的路径拿到的。
                # 没有基线就分不清哪些文件是这次转存带来的，不提交。
                self._fail_reserved_task(
                    task,
                    "reservation_reconciliation_required",
                    "转存提交前缺少目录基线，未请求 115",
                )
                return
            now = utcnow()
            transfer = self.store.update_transfer(
                transfer["id"],
                state="submitting",
                submit_result={
                    "baselineIds": [item["id"] for item in baseline.files],
                    "snapshotTruncated": baseline.truncated,
                },
                submitted_at=iso(now),
                request_receipt=(iso(now), cid, receipt("prepared", reason="prepared")),
                request_account_key=(account_key(getattr(client,"cookie",None))
                                     if resource_url_hash(candidate["transfer_url"])==transfer["url_hash"] else None),
                deadline_at=iso(now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS)),
                last_checked_at=iso(now),
                receive_phase="submitted",
                provider_receive_state=None,
                provider_receive_id=None,
                provider_code=None,
                provider_progress=None,
                provider_target_cid=None,
                provider_file_refs=[],
                provider_next_check_at=None,
                provider_message=None,
                provider_checked_at=None,
                provider_unconfirmed_checks=0,
                provider_terminal_at=None,
                receive_not_found_since=None,
                last_receive_checked_at=None,
                receive_check_count=0,
            )
            submission_url = candidate["transfer_url"]
            if reservation_decision is not None:
                try:
                    submission = DeliveryReservationService(self.conn).assert_submit_active(
                        reservation_decision.reservation.id, task["id"]
                    )
                except DeliveryReservationError as exc:
                    if exc.code != "reservation_task_held":
                        self._fail_reserved_task(task, exc.code, "转存提交许可已失效，未请求 115")
                    return
                if submission is not None:
                    if (submission.url != submission_url or submission.target_dir != target_dir
                            or tuple(submission.selected_file_ids) != preflight_selection):
                        self._fail_reserved_task(task, "identity_submit_request_changed", "转存请求已变化，未请求 115")
                        return
            if hasattr(client,"list_bound_directory"):
                bound=self.conn.execute("SELECT cid FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],)).fetchone()
                if (not bound or bound["cid"]!=cid or physical_dir!=acquisition.physical_root(self.conn,transfer)
                        or os.getenv("AUTOMEDIA_PAUSE_ACQUISITION")=="1"):
                    self._fail_reserved_task(task,"identity_submit_request_changed","获取授权或目录已变化，未请求 115")
                    return
            result = await self._offload_once(
                task, transfer, candidate, client, submission_url, physical_dir, cid, file_ids,
            )
            if result is None:
                return
            if physical_dir != target_dir:
                result = {**result, "target_cid": cid}
            recorded = self._record_submission(task, transfer, candidate, result, baseline, cid)
            if recorded is None:
                return
            transfer = recorded
        transfer_action, completion_term = self._transfer_terms(candidate["transfer_url"])
        shared_action = "转存" if completion_term == "转存" else "离线下载"
        self.store.transition(
            task["id"],
            TaskState.TRANSFERRING,
            "transfer",
            f"已复用整季{shared_action}结果，正在匹配本集文件"
            if transfer["state"] == "completed"
            else (
                "115 返回已转存过，正在核验原转存"
                if completion_term == "转存"
                else "115 已有相同的离线任务，正在核验原任务"
            )
            if transfer.get("provider_receive_state") in {"duplicate", "already_received"}
            else "115 已返回完成，正在核验目标目录"
            if transfer.get("receive_phase") == "provider_completed"
            else "115 已接受，正在核验目标目录"
            if transfer.get("provider_receive_state") == "pending"
            else f"{transfer_action}进行中，{completion_term}完成后将继续处理",
            {"transfer_job_id": transfer["id"], "cloud_drive_id": drive["id"]},
            utcnow(),
        )

    async def _offload_once(
        self, task: dict, transfer: dict, candidate: dict, client: Any,
        submission_url: str, physical_dir: str, cid: str | None, file_ids: list[str] | None,
    ) -> dict | None:
        """Submit only after the final authorization check. Never replay an ambiguous write."""
        try:
            result = await client.offload(
                submission_url,
                physical_dir,
                target_cid=cid, file_ids=file_ids,
            )
            if not isinstance(result, dict):
                raise Pan115ShareUncertainError("115 未返回转存结果")
            return result
        except Pan115AccessCodeError as exc:
            self._fail_access_code(task, transfer, candidate, exc, cid=cid)
            return None
        except Pan115ShareInvalidError as exc:
            self.store.update_transfer(transfer["id"], state="failed", failure_code=exc.code,
                request_receipt=(transfer["submitted_at"],cid,receipt("rejected",reason="refused") if exc.receive_rejected else receipt("unknown",reason="unconfirmed")))
            await self._retire_share_if_corroborated(candidate, exc.code, str(exc))
            schedule_invalid_share_retry(self.store, task, str(exc))
            return None
        except Pan115ShareNotReceivableError as exc:
            detail = str(exc)
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code="share_not_receivable",
                request_receipt=(transfer["submitted_at"], cid, receipt("rejected", reason="refused")),
                receive_phase="failed",
                provider_code=exc.provider_code,
                provider_message=detail,
                provider_terminal_at=iso(),
            )
            self.resources.mark_share_suspected(
                candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                "share_not_receivable",
                detail,
            )
            self.store.fail(
                task["id"],
                "transfer",
                "share_not_receivable",
                f"{detail}；已把这个来源排到最后，重新检索时优先换源",
                exc.provider_code == "4100018",
                TaskState.PENDING_SEARCH,
            )
            return None
        except Pan115ShareReceiveRejectedError as exc:
            detail = "115 拒绝了转存请求，未判定分享失效；请确认目标目录和 Cookie 后重试" + (
                f"（错误码 {exc.provider_code}）" if exc.provider_code else ""
            )
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code="share_receive_rejected",
                request_receipt=(transfer["submitted_at"], cid, receipt("rejected", reason="refused")),
                receive_phase="failed",
                provider_code=exc.provider_code,
                provider_message=detail,
                provider_terminal_at=iso(),
            )
            if await self._retire_share_if_corroborated(
                candidate, "share_receive_rejected", detail
            ):
                schedule_invalid_share_retry(
                    self.store, task, f"{detail}；PanSou 复检同样判定失效"
                )
                return None
            self.store.fail(
                task["id"],
                "transfer",
                "share_receive_rejected",
                detail,
                exc.provider_code == "4200045",
                TaskState.PENDING_TRANSFER,
            )
            return None
        except Pan115OfflineRejectedError as exc:
            detail = str(exc)
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code="offline_link_rejected",
                request_receipt=(transfer["submitted_at"], cid, receipt("rejected", reason="refused")),
                receive_phase="failed",
                provider_code=exc.provider_code,
                provider_message=detail,
                provider_terminal_at=iso(),
            )
            self.store.fail(
                task["id"],
                "transfer",
                "offline_link_rejected",
                detail,
                False,
                TaskState.PENDING_SEARCH,
            )
            return None
        except Pan115ShareUncertainError as exc:
            offline = transfer_type_for_url(
                candidate.get("transfer_url") or candidate.get("url") or ""
            ) in {"ed2k", "magnet"}
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                request_receipt=(transfer["submitted_at"], cid, receipt("unknown", reason="unconfirmed")),
                failure_code="offline_unconfirmed"
                if offline
                else "share_unavailable_uncertain",
            )
            if not offline:
                self.resources.mark_share_suspected(
                    candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                    "share_unavailable_uncertain",
                    str(exc),
                )
            self.store.fail(
                task["id"],
                "transfer",
                "offline_unconfirmed" if offline else "share_unavailable_uncertain",
                (
                    "115 离线任务结果未确认，请先在 115 核对任务和目标目录；"
                    if offline
                    else "115 未确认本次接收是否生效，请先在 115 核对接收记录和目标目录；"
                )
                + f"{exc}",
                False,
                TaskState.PENDING_SEARCH,
            )
            return None
        except Pan115PermanentError as exc:
            detail = safe_error_text(exc)
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code=exc.code,
                request_receipt=(
                    (transfer["submitted_at"], cid, receipt("unknown", reason="unconfirmed"))
                    if transfer.get("submitted_at")
                    else None
                ),
                receive_phase="failed",
                provider_message=detail,
                provider_terminal_at=iso(),
            )
            self.store.fail(
                task["id"], "transfer", exc.code, detail, True, TaskState.PENDING_SEARCH
            )
            return None

    def _record_submission(
        self, task: dict, transfer: dict, candidate: dict, result: dict, baseline: TempSnapshot, requested_cid: str | None,
    ) -> dict | None:
        self.resources.clear_share_suspicion(
            candidate.get("share_hash") or resource_share_hash(candidate["url"]),
            "115 已受理转存请求",
        )
        provider_state = str(result.get("provider_state") or "unknown")
        provider_id = str(result.get("provider_receive_id") or "").strip() or None
        provider_target = (
            str(result.get("provider_target_cid") or result.get("target_cid") or "").strip()
            or None
        )
        target_cid = str(result.get("target_cid") or "").strip()
        if ((provider_target and target_cid and provider_target != target_cid) or
                (requested_cid and any(target and target != requested_cid for target in (provider_target, target_cid)))):
            detail = "115 返回的目标目录与本次选择不一致"
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code="provider_target_mismatch",
                request_receipt=(transfer["submitted_at"], requested_cid, target_conflict(result)),
                receive_phase="failed",
                **{
                    **self._provider_transfer_fields(result, result.get("target_cid")),
                    "provider_message": detail,
                },
            )
            self.store.fail(
                task["id"],
                "transfer",
                "provider_target_mismatch",
                detail,
                False,
                TaskState.PENDING_TRANSFER,
            )
            return None
        if provider_state == "failed":
            detail = self._provider_failure_detail(result)
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                failure_code="provider_receive_failed",
                request_receipt=(transfer["submitted_at"], requested_cid, normalized_receipt(result)),
                receive_phase="failed",
                provider_terminal_at=iso(),
                **self._provider_transfer_fields(result, result.get("target_cid")),
            )
            self.store.fail(
                task["id"],
                "transfer",
                "provider_receive_failed",
                detail,
                False,
                TaskState.PENDING_TRANSFER,
            )
            return None
        refs = self._provider_file_refs_to_files(
            result.get("provider_file_refs"), str(transfer.get("target_dir") or "")
        )
        if provider_state == "completed" and (not refs):
            phase = "provider_completed"
        elif provider_state == "completed":
            phase = "discovered"
        elif provider_state in {"duplicate", "already_received"} and (not provider_id):
            phase = "reconciling"
        elif provider_state == "pending" and provider_id:
            phase = "waiting_confirmation"
        elif provider_state == "pending":
            phase = "reconciling"
        else:
            phase = "reconciling"
        now = utcnow()
        provider_deadline = (
            now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS)
            if provider_id and provider_state in {"pending", "duplicate", "already_received"}
            else now + timedelta(seconds=TRANSFER_UNCONFIRMED_WINDOW_SECONDS)
        )
        return self.store.update_transfer(
            transfer["id"],
            state="transferring",
            request_receipt=(transfer["submitted_at"], requested_cid, normalized_receipt(result)),
            submit_result={
                "result": result,
                "baselineIds": [item["id"] for item in baseline.files],
                "snapshotTruncated": baseline.truncated,
            },
            discovered_files=refs,
            stable_observations=0,
            receive_phase=phase,
            deadline_at=iso(provider_deadline),
            provider_unconfirmed_checks=0,
            **self._provider_transfer_fields(result, result.get("target_cid")),
        )

    def _replacement_target_missing(self, task: Dict[str, Any], context: Any) -> bool:
        try:
            if not replacement_target_present(self.conn, task, context):
                return True
        except InventoryUnavailable:
            self.store.release(task["id"], utcnow() + timedelta(seconds=60))
            return False
        self._fail_reserved_task(task, "replacement_episode_present", "库存已有本集，已停止换源")
        return False

    def _delay_link_recheck(
        self, task: Dict[str, Any], detail: str, expires_at: Optional[str]
    ) -> None:
        run_at = parse_iso(expires_at) or (utcnow() + timedelta(minutes=30))
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        self.store.transition(
            task["id"],
            TaskState.PENDING_TRANSFER,
            "link_check",
            f"{detail}；将在链接检测缓存过期后重试",
            next_run_at=run_at,
        )

    def _schedule_search_after_link_expiry(
        self, task: Dict[str, Any], health: Dict[str, Any]
    ) -> None:
        run_at = parse_iso(health.get("expires_at")) or (utcnow() + timedelta(minutes=30))
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        self.store.transition(
            task["id"],
            TaskState.PENDING_SEARCH,
            "link_check",
            "分享链接已失效，等待检测缓存过期后重新搜索",
            {"selected_candidate_id": None, "forced_candidate_id": None},
            run_at,
        )

    def _fail_access_code(self, task, transfer, candidate, error: Pan115AccessCodeError, *, cid: str | None = None) -> None:
        if candidate.get("origin_id"):
            self.resources.mark_origin_access_error(candidate["origin_id"], str(error))
        self.store.update_transfer(transfer["id"], state="failed", failure_code="access_code_invalid",
            request_receipt=((transfer["submitted_at"],cid,receipt("rejected",reason="refused") if error.receive_rejected else receipt("unknown",reason="unconfirmed")) if cid and transfer.get("submitted_at") else None))
        self.store.fail(
            task["id"], "transfer", "access_code_invalid",
            "该来源访问码无效，已禁用此来源" if candidate.get("origin_id") else "访问码无效，请核对后重试",
            True, TaskState.PENDING_SEARCH,
        )

    async def _retire_share_if_corroborated(
        self,
        candidate: Dict[str, Any],
        code: str,
        detail: str,
    ) -> bool:
        """Retire a share for good only when PanSou says what 115 just said.

        115 answers about *this* account's ability to receive the share, so a
        refusal there is as often 风控, a wrong target directory, or a duplicate
        receive as it is a dead link.  One provider is not enough evidence to
        delete a share from every future search.  It leaves the candidate pool
        permanently only when the independent index reports the link dead too;
        anything weaker is recorded as suspected and stays retryable.
        """
        share_hash = candidate.get("share_hash") or resource_share_hash(candidate["url"])
        transfer_url = candidate.get("transfer_url") or candidate["url"]
        health: Dict[str, Any] = {}
        try:
            checks = await self.dependencies.check_links(
                [
                    {
                        **candidate,
                        "_access_code": resource_access_code(transfer_url),
                    }
                ],
                force=True,
            )
            health = checks.get(resource_url_hash(transfer_url)) or {}
        except PansouSearchError as exc:
            # No second opinion available is not a second opinion.
            logger.info("PanSou 复检不可用，保留疑似状态：%s", exc)
        if health.get("state") != "bad":
            self.resources.mark_share_suspected(share_hash, code, detail)
            return False
        summary = str(health.get("summary") or "PanSou 判定链接失效")
        self.resources.mark_share_invalid(
            share_hash,
            code if code in PERMANENT_SHARE_CODES else "share_unavailable_confirmed",
            f"{detail}；PanSou 复检同样判定失效：{summary}",
        )
        return True

    @staticmethod
    def _confirmation_deadline_fields(transfer: Dict[str, Any], now: datetime) -> Dict[str, Any]:
        """Set the confirmation deadline once, never extend it.

        A provider that keeps reporting "pending" must not be able to push the
        deadline forward on every poll; that would make ``transfer_timeout``
        unreachable and keep the task polling 115 indefinitely.
        """
        if str(transfer.get("deadline_at") or "").strip():
            return {}
        return {"deadline_at": iso(now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS))}

    @staticmethod
    def _provider_file_refs_to_files(
        refs: Any,
        target_dir: str,
        snapshot_files: Optional[List[Dict[str, Any]]] = None,
        snapshot_directories: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """Convert safe provider file references into the snapshot shape."""
        if not isinstance(refs, list):
            return []
        root = target_dir.rstrip("/") or "/"
        files: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for item in refs:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            if root != "/" and path and not (path == root or path.startswith(root + "/")):
                continue
            file_id = str(item.get("id") or path).strip()
            name = str(item.get("name") or Path(path).name).strip()
            if not file_id or not name or file_id in seen:
                continue
            resolved_path = (path or (root.rstrip("/") + "/" + name)).rstrip("/") or "/"
            if snapshot_files is not None:
                # Folder names are not identity: an older offline task may
                # refer to a same-named pack in a different directory. Only
                # expand a folder ID actually observed below this target.
                directory_path = (snapshot_directories or {}).get(file_id)
                referenced = [
                    entry for entry in snapshot_files
                    if str(entry.get("id") or "") == file_id
                    or (
                        directory_path is not None
                        and (root == "/" or directory_path.startswith(root + "/"))
                        and directory_path != root
                        and str(entry.get("path") or "").startswith(directory_path.rstrip("/") + "/")
                    )
                ]
                if referenced:
                    for entry in referenced:
                        entry_id = str(entry.get("id") or "")
                        if entry_id and entry_id not in seen:
                            seen.add(entry_id)
                            files.append(entry)
                    continue
                if directory_path is not None or Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
            seen.add(file_id)
            files.append(
                {
                    "id": file_id,
                    "name": name,
                    "path": resolved_path,
                    "size": max(0, int(item.get("size") or 0)),
                    "pickcode": item.get("pickcode"),
                }
            )
        return files

    def _provider_transfer_fields(
        self,
        result: Dict[str, Any],
        target_cid: Optional[str],
        checked_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Map the normalized Pan115 response to persisted transfer fields."""
        fields: Dict[str, Any] = {
            "provider_receive_state": result.get("provider_state") or "unknown",
            "provider_receive_id": result.get("provider_receive_id"),
            "provider_code": result.get("provider_code"),
            "provider_progress": result.get("provider_progress"),
            "provider_target_cid": result.get("provider_target_cid") or target_cid,
            "provider_file_refs": result.get("provider_file_refs") or [],
            "provider_message": result.get("provider_message"),
            "provider_next_check_at": result.get("provider_next_check_at"),
            "provider_checked_at": checked_at or iso(),
        }
        return fields

    def _provider_failure_detail(self, result: Dict[str, Any]) -> str:
        message = str(result.get("provider_message") or "115 返回明确失败")
        code = str(result.get("provider_code") or "").strip()
        return f"115 明确返回失败：{message}" + (f"（错误码 {code}）" if code else "")

    async def _confirm_transfer(self, task: Dict[str, Any]) -> None:
        try:
            await self._confirm_transfer_impl(task)
        finally:
            if task.get("completion_policy") == "asset_delivery_v1":
                self._sync_reservation_outcome(task["id"])

    async def _confirm_inherited(self, task: dict, transfer: dict, saved: Any) -> None:
        """Only provider history for the original request can settle an inherited permit."""
        from dataclasses import asdict
        from app.contracts.episode_identity import digest
        from app.services.episode_identity.submission import _request
        from app.services.episode_identity.cutover import hold_for_identity

        transfer_id = transfer["id"]
        task_id = task["id"]
        from app.contracts.episode_identity import EpisodeIdentityError

        def active() -> bool:
            current = self.store.get_task(task_id)
            return (
                current["state"] == "transferring"
                and current["transfer_job_id"] == transfer_id
                and not current.get("delivery_hold_reason")
            )

        def hold(reason: str) -> None:
            with write_transaction(self.conn):
                if active():
                    hold_for_identity(self.conn, task_id, None, reason)

        original = self.conn.execute(
            "SELECT * FROM transfer_job WHERE id=?", (transfer_id,)
        ).fetchone()
        try:
            fingerprint = digest(asdict(_request(original)))
        except EpisodeIdentityError:
            hold("identity_original_transfer_review")
            return
        context = self._delivery_context(task)
        if (
            saved["request_sha256"] != fingerprint
            or context.drive_id != transfer["drive_id"]
            or context.transfer_target_dir != transfer["target_dir"]
        ):
            hold("identity_original_transfer_review")
            return

        if transfer["state"] not in ("completed", "failed", "cancelled"):
            if self._defer_provider_poll(task, transfer, on_timeout=lambda: hold("identity_original_transfer_review")):
                return
            _, client = self.dependencies.drive(context.drive_id)
            provider_id = transfer.get("provider_receive_id")
            target = await client.get_dir_id(transfer["target_dir"])
            if not target or transfer.get("provider_target_cid") not in (None, "", target):
                hold("identity_original_transfer_review")
                return
            since = transfer.get("submitted_at") or saved["authorized_at"]
            if transfer["transfer_type"] == "share":
                share, _ = Pan115Client._share_credentials(transfer["url"])
                status = await client.share_receive_status(
                    share,
                    target,
                    submitted_at=since,
                    provider_receive_id=provider_id,
                    exact_request=True,
                )
            elif provider_id:
                status = await client.offline_task_status(provider_id)
            else:
                from app.domain import download_link_hash

                content_hash = download_link_hash(transfer["url"])
                if not content_hash:
                    hold("identity_original_transfer_review")
                    return
                status = await client.offline_task_status(
                    content_hash, original_target=target, submitted_at=since
                )
            self._delivery_context(self.store.get_task(task_id))
            observed_due = acquisition.future_provider_deadline(
                transfer.get("provider_next_check_at"), status.get("providerNextCheckAt"))
            if observed_due and status.get("state") != "failed":
                with write_transaction(self.conn):
                    if not active() or self._delivery_context(self.store.get_task(task_id)) != context:
                        return
                    acquisition.preserve_provider_deadline(self.conn, transfer, observed_due)
                current = self.store.get_transfer(transfer_id)
                if self._defer_provider_poll(task, current, on_timeout=lambda: hold("identity_original_transfer_review")):
                    return
                # A changed row must be evaluated anew. No additional provider IO.
                if current["state"] not in {"completed", "failed", "cancelled"}:
                    self.store.release(task_id, parse_iso(observed_due))
                return
            if status.get("reason") == "original_request_ambiguous":
                hold("identity_original_transfer_review")
                return
            receipt = status.get("providerReceiveId") if status.get("found") is not False else None
            same_id = bool(receipt and provider_id and receipt == provider_id)
            observed, authorized = parse_iso(status.get("recordAt")), parse_iso(since)
            timed = bool(
                observed and authorized and abs((observed - authorized).total_seconds()) <= 1800
            )
            if (provider_id and receipt and provider_id != receipt) or (
                status.get("providerTargetCid") and str(status["providerTargetCid"]) != target
            ):
                hold("identity_original_transfer_review")
                return
            # A shared directory or an old receive of the same share is insufficient evidence.
            if same_id or (timed and receipt and str(status.get("providerTargetCid")) == target):
                fields = {
                    "provider_receive_id": receipt,
                    "provider_target_cid": target,
                    "provider_checked_at": iso(),
                    "state": "transferring",
                }
                refs = status.get("providerFileRefs") or transfer.get("provider_file_refs") or []
                if refs:
                    fields["provider_file_refs"] = refs
                if status.get("state") == "failed":
                    fields.update(
                        state="failed",
                        receive_phase="failed",
                        failure_code="original_transfer_failed",
                    )
                if status.get("state") == "completed" and refs:
                    listing = await self._snapshot_temp(client, transfer["target_dir"])
                    files = self._provider_file_refs_to_files(
                        refs, transfer["target_dir"], listing.files, listing.directories
                    )
                    if files:
                        fields.update(
                            state="completed", receive_phase="completed", discovered_files=files
                        )
                # A callback may have committed its result while the reads were in flight.
                with write_transaction(self.conn):
                    current_task = self.store.get_task(task_id)
                    if (
                        current_task["transfer_job_id"] != transfer_id
                        or current_task["state"] != "transferring"
                        or current_task.get("delivery_hold_reason")
                        or self._delivery_context(current_task) != context
                    ):
                        return
                    current = self.store.get_transfer(transfer_id)
                    if current["updated_at"] == transfer["updated_at"] and current["state"] not in (
                        "completed",
                        "failed",
                        "cancelled",
                    ):
                        transfer = self.store.update_transfer(transfer_id, **fields)
                    else:
                        transfer = current
        with write_transaction(self.conn):
            if not active():
                return
            transfer = self.store.get_transfer(transfer_id)
            if transfer["state"] in ("failed", "cancelled"):
                self.store.fail(
                    task_id,
                    "transfer",
                    "original_transfer_failed",
                    "115 已确认原请求失败，已保留原回执",
                    False,
                    TaskState.TRANSFERRING,
                )
                return
            if transfer["state"] != "completed":
                self.store.release(
                    task_id, utcnow() + timedelta(seconds=TRANSFER_DISCOVERY_POLL_SECONDS)
                )
                return
            if not saved["source_json"]:
                self.store.fail(
                    task_id,
                    "transfer",
                    "file_identity_unconfirmed",
                    "原转存已确认，请在「指认文件」中核对接收文件及剧集编号",
                    False,
                    TaskState.TRANSFERRING,
                )
                return
        from app.services.episode_identity.execution_files import settle_received_files_async

        await settle_received_files_async(
            self.conn, task_id, lambda: self._delivery_context(self.store.get_task(task_id))
        )

    async def _confirm_transfer_impl(self, task: Dict[str, Any]) -> None:
        if not task.get("transfer_job_id"):
            if not self.dependencies.require_cloud_path(
                task, "tempDir", "transfer", TaskState.TRANSFERRING
            ):
                return
            self.store.fail(
                task["id"],
                "transfer",
                "transfer_missing",
                "未找到本次转存记录，请从转存阶段重试",
                True,
                TaskState.PENDING_TRANSFER,
            )
            return
        transfer = self.store.get_transfer(task["transfer_job_id"])
        inherited = self.conn.execute(
            """SELECT saved.*,owner.source_json,g.authorized_at FROM episode_cutover_request saved
            JOIN episode_cutover_owner owner ON owner.transfer_id=saved.transfer_id
            LEFT JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=saved.transfer_id
            WHERE owner.task_id=? AND saved.transfer_id=? AND NOT EXISTS (
                SELECT 1 FROM episode_transfer_submission v WHERE v.transfer_job_id=saved.transfer_id)""",
            (task["id"], transfer["id"]),
        ).fetchone()
        if inherited is not None:
            await self._confirm_inherited(task, transfer, inherited)
            return
        target_dir = str(transfer.get("target_dir") or "").strip()
        if not target_dir:
            self.store.fail(
                task["id"],
                "transfer",
                "tempDir_not_configured",
                "未选择 115 临时目录，请在系统设置中选择后手动重试",
                True,
                TaskState.PENDING_TRANSFER,
            )
            return
        if self._defer_provider_poll(task, transfer):
            return
        drive, client = self.dependencies.drive(transfer["drive_id"])
        transfer_action, completion_term = self._transfer_terms(transfer.get("url"))
        if transfer["state"] == "failed":
            failure_code = str(transfer.get("failure_code") or "transfer_failed")
            confirmed_no_effect = (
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
            ) and not (
                transfer.get("provider_receive_id")
                or transfer.get("provider_file_refs")
                or transfer.get("discovered_files")
            )
            failure_detail = (
                "原转存尚未确认，请核对 115 接收记录与目录"
                if failure_code in {"provider_unconfirmed", "duplicate_unresolved"}
                else f"共享{completion_term}任务失败"
            )
            self.store.fail(
                task["id"],
                "transfer",
                failure_code,
                failure_detail,
                confirmed_no_effect,
                TaskState.PENDING_TRANSFER,
            )
            return
        binding = self.conn.execute("SELECT * FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],)).fetchone()
        if binding is None and hasattr(client,"list_bound_directory") and transfer["state"]!="completed":
            binding={"path":transfer["target_dir"],"cid":transfer.get("provider_target_cid"),"expected_json":"[]","legacy":True}
        if binding is not None and transfer["state"]!="completed":
            acquisition.physical_root(self.conn,transfer)
            if not await self._confirm_batch(task,transfer,client,binding):
                return
            transfer=self.store.get_transfer(transfer["id"])
        if binding is None and transfer["state"] == "completed" and not any(
            Path(item.get("name") or "").suffix.lower() in VIDEO_EXTENSIONS
            for item in transfer.get("discovered_files") or []
        ):
            snapshot = await self._snapshot_temp(client, target_dir)
            recovered = self._provider_file_refs_to_files(
                transfer.get("provider_file_refs") or transfer.get("discovered_files"),
                target_dir,
                snapshot.files,
                snapshot.directories,
            )
            if recovered:
                submit_result = dict(transfer.get("submit_result") or {})
                submit_result["snapshotTruncated"] = snapshot.truncated
                transfer = self.store.update_transfer(
                    transfer["id"], discovered_files=recovered, submit_result=submit_result
                )
        if transfer["state"] != "completed":
            confirmed = await self._poll_received_files(task, transfer, client, target_dir, completion_term)
            if confirmed is None:
                return
            transfer = confirmed
        await self._settle_transfer(task, transfer, completion_term)

    def _defer_provider_poll(self, task: dict, transfer: dict, on_timeout: Callable[[], None] | None = None) -> bool:
        """Do not query any provider endpoint before its not-before time.

        Preserve the original confirmation timeout, without a final remote probe.
        """
        now = utcnow()
        due = parse_iso(transfer.get("provider_next_check_at"))
        pending = (transfer["state"] == "transferring" or
                   (on_timeout is not None and transfer["state"] not in {"completed", "failed", "cancelled"}))
        if not pending or due is None or due <= now:
            return False
        current = self.store.get_task(task["id"])
        if (current["state"] != "transferring" or current["transfer_job_id"] != transfer["id"]
                or current.get("delivery_hold_reason")):
            return True
        deadline = parse_iso(transfer.get("deadline_at"))
        if deadline and deadline <= now:
            if on_timeout:
                on_timeout()
                return True
            with self.conn:
                changed = self.conn.execute(
                    """UPDATE transfer_job SET state='failed',receive_phase='timed_out',
                       failure_code='provider_unconfirmed',updated_at=?
                       WHERE id=? AND state='transferring' AND updated_at=?""",
                    (iso(now), transfer["id"], transfer["updated_at"]),
                )
                if changed.rowcount:
                    self.store.fail(task["id"], "transfer", "provider_unconfirmed",
                                    "已到核查期限，115 仍要求等待，未重复提交", False, TaskState.PENDING_TRANSFER)
        else:
            self.store.release(task["id"], min(due, deadline) if deadline else due)
        return True

    async def _poll_received_files(
        self, task: dict, transfer: dict, client: Any, target_dir: str, completion_term: str,
    ) -> dict | None:
        """Return the confirmed transfer, or leave the task delayed or failed."""
        last_checked = parse_iso(transfer.get("last_checked_at"))
        phase_before = transfer.get("receive_phase") or "submitted"
        floor = timedelta(
            seconds=TRANSFER_STABILITY_POLL_SECONDS
            if phase_before == "discovered"
            else TRANSFER_DISCOVERY_POLL_SECONDS
        )
        if (
            last_checked
            and utcnow() - last_checked < floor
            and (phase_before != "provider_completed")
        ):
            self.store.release(task["id"], last_checked + floor)
            return None
        deadline = parse_iso(transfer.get("deadline_at"))
        deadline_expired = bool(deadline and utcnow() >= deadline)
        submit_result = dict(transfer.get("submit_result") or {})
        receive_result = submit_result.get("result") or {}
        duplicate_share = receive_result.get("type") == "share" and receive_result.get(
            "duplicate"
        )
        verify_hits = (
            duplicate_share
            and transfer.get("discovered_files")
            and submit_result.get("duplicateSearchMatchedCount")
        )
        if verify_hits:
            # A normal directory snapshot can be cached for 110 seconds.
            # Sample known deep hits directly during the 30-second stability polls.
            verified = await self._recover_duplicate_received_files(
                task, client, transfer, target_dir
            )
            transfer = self.store.get_transfer(transfer["id"])
            submit_result = dict(transfer.get("submit_result") or {})
            snapshot = TempSnapshot(verified, True, {})
        else:
            snapshot = await self._snapshot_temp(client, target_dir)
        baseline_ids = set(submit_result.get("baselineIds") or [])
        discovered = [item for item in snapshot.files if item["id"] not in baseline_ids]
        submit_result["snapshotTruncated"] = snapshot.truncated
        provider_id = (
            str(
                transfer.get("provider_receive_id")
                or receive_result.get("provider_receive_id")
                or ""
            ).strip()
            or None
        )
        provider_refs = (
            transfer.get("provider_file_refs") or receive_result.get("provider_file_refs") or []
        )
        provider_files = self._provider_file_refs_to_files(
            provider_refs, target_dir, snapshot.files, snapshot.directories
        )
        if not discovered and provider_files:
            discovered = provider_files
        if not discovered and receive_result.get("type") == "offline" and provider_id:
            offline_status = await client.offline_task_status(provider_id)
            submit_result["offlineStatus"] = offline_status
            offline_state = str(offline_status.get("state") or "unknown")
            offline_refs = offline_status.get("providerFileRefs") or []
            offline_files = self._provider_file_refs_to_files(
                offline_refs, target_dir, snapshot.files, snapshot.directories
            )
            if offline_files:
                discovered = offline_files
            now = utcnow()
            transfer = self.store.update_transfer(
                transfer["id"],
                submit_result=submit_result,
                **self._provider_transfer_fields(
                    {
                        "provider_state": offline_state,
                        "provider_receive_id": offline_status.get("providerReceiveId")
                        or provider_id,
                        "provider_progress": offline_status.get("providerProgress"),
                        "provider_target_cid": offline_status.get("providerTargetCid")
                        or receive_result.get("provider_target_cid"),
                        "provider_file_refs": offline_refs,
                        "provider_message": offline_status.get("providerMessage"),
                        "provider_next_check_at": offline_status.get("providerNextCheckAt"),
                        "provider_code": offline_status.get("providerCode")
                        or receive_result.get("provider_code"),
                    },
                    receive_result.get("target_cid"),
                    iso(now),
                ),
                last_receive_checked_at=iso(now),
                receive_check_count=int(transfer.get("receive_check_count") or 0) + 1,
            )
            if offline_state == "failed" and (not discovered):
                self.store.update_transfer(
                    transfer["id"],
                    state="failed",
                    receive_phase="failed",
                    failure_code="offline_provider_failed",
                    provider_terminal_at=iso(now),
                )
                self.store.fail(
                    task["id"],
                    "transfer",
                    "offline_provider_failed",
                    f"115 离线任务失败：{offline_status.get('providerMessage') or '任务已失败'}",
                    True,
                    TaskState.PENDING_TRANSFER,
                )
                return None
            if self._defer_provider_poll(task, transfer):
                return None
            if offline_state == "pending":
                transfer = self.store.update_transfer(
                    transfer["id"],
                    receive_phase="waiting_confirmation",
                    **self._confirmation_deadline_fields(transfer, now),
                )
        if not discovered and duplicate_share and not verify_hits:
            recovered = await self._recover_duplicate_received_files(
                task, client, transfer, target_dir
            )
            transfer = self.store.get_transfer(transfer["id"])
            submit_result = dict(transfer.get("submit_result") or {})
            submit_result["snapshotTruncated"] = snapshot.truncated
            receive_result = submit_result.get("result") or receive_result
            if recovered:
                submit_result["snapshotTruncated"] = False
                discovered = [item for item in recovered if item["id"] not in baseline_ids]
        receive_status: Dict[str, Any] = {}
        if not discovered and receive_result.get("type") == "share":
            share_code = str(receive_result.get("share_code") or "").strip()
            target_cid = str(receive_result.get("target_cid") or "").strip()
            if share_code and target_cid:
                receive_status = await client.share_receive_status(
                    share_code,
                    target_cid,
                    submitted_at=transfer.get("submitted_at"),
                    provider_receive_id=provider_id,
                )
                submit_result["receiveStatus"] = receive_status
                now = utcnow()
                receive_check_count = int(transfer.get("receive_check_count") or 0) + 1
                status = receive_status.get("state") or "unknown"
                if (
                    status == "duplicate"
                    or str(receive_status.get("providerCode") or "") == "4100024"
                ):
                    status = "already_received"
                status_id = (
                    str(receive_status.get("providerReceiveId") or provider_id or "").strip()
                    or None
                )
                status_refs = receive_status.get("providerFileRefs") or []
                status_files = self._provider_file_refs_to_files(
                    status_refs, target_dir, snapshot.files, snapshot.directories
                )
                if status_files:
                    discovered = status_files
                provider_id = status_id
                status_target = str(receive_status.get("providerTargetCid") or "").strip()
                if status_target and status_target != target_cid:
                    self.store.update_transfer(
                        transfer["id"],
                        state="failed",
                        receive_phase="failed",
                        failure_code="provider_target_mismatch",
                        provider_terminal_at=iso(now),
                    )
                    self.store.fail(
                        task["id"],
                        "transfer",
                        "provider_target_mismatch",
                        "115 接收记录的目标目录与本次转存目录不一致",
                        False,
                        TaskState.PENDING_TRANSFER,
                    )
                    return None
                not_found_since = transfer.get("receive_not_found_since")
                if status in {"not_found", "unknown"} and not_found_since is None:
                    not_found_since = iso(now)
                status_result = {
                    "provider_state": status,
                    "provider_receive_id": status_id,
                    "provider_progress": receive_status.get("providerProgress"),
                    "provider_target_cid": receive_status.get("providerTargetCid"),
                    "provider_file_refs": status_refs,
                    "provider_message": receive_status.get("providerMessage"),
                    "provider_next_check_at": receive_status.get("providerNextCheckAt"),
                    "provider_code": receive_status.get("providerCode")
                    or receive_result.get("provider_code"),
                }
                transfer = self.store.update_transfer(
                    transfer["id"],
                    submit_result=submit_result,
                    **self._provider_transfer_fields(status_result, target_cid, iso(now)),
                    receive_not_found_since=not_found_since,
                    last_receive_checked_at=iso(now),
                    receive_check_count=receive_check_count,
                )
                if status == "failed" and (not discovered):
                    self.store.update_transfer(
                        transfer["id"],
                        state="failed",
                        receive_phase="failed",
                        failure_code="provider_receive_failed",
                        provider_terminal_at=iso(now),
                    )
                    self.store.fail(
                        task["id"],
                        "transfer",
                        "provider_receive_failed",
                        f"115 明确返回失败：{receive_status.get('providerMessage') or '接收记录已失败'}",
                        False,
                        TaskState.PENDING_TRANSFER,
                    )
                    return None
                if status == "completed" and (not discovered):
                    self.store.update_transfer(
                        transfer["id"],
                        state="failed",
                        receive_phase="failed",
                        failure_code="provider_completed_no_files",
                        provider_terminal_at=iso(now),
                    )
                    self.store.fail(
                        task["id"],
                        "transfer",
                        "provider_completed_no_files",
                        "115 已返回转存完成，但目标目录没有文件，请检查目标目录后重试",
                        False,
                        TaskState.PENDING_TRANSFER,
                    )
                    return None
                if self._defer_provider_poll(task, transfer):
                    return None
                if status in {"pending", "duplicate", "already_received"} and status_id:
                    transfer = self.store.update_transfer(
                        transfer["id"],
                        receive_phase="waiting_confirmation",
                        **self._confirmation_deadline_fields(transfer, now),
                    )
                elif (
                    status in {"duplicate", "already_received", "not_found", "unknown"}
                    and (not status_id)
                    and (not discovered)
                ):
                    checks = int(transfer.get("provider_unconfirmed_checks") or 0) + 1
                    transfer = self.store.update_transfer(
                        transfer["id"],
                        receive_phase="reconciling",
                        provider_unconfirmed_checks=checks,
                    )
                    if checks >= TRANSFER_UNCONFIRMED_MAX_CHECKS or deadline_expired:
                        self.store.update_transfer(
                            transfer["id"],
                            state="failed",
                            receive_phase="duplicate_unresolved",
                            failure_code="provider_unconfirmed",
                            provider_terminal_at=iso(now),
                        )
                        self.store.fail(
                            task["id"],
                            "transfer",
                            "provider_unconfirmed",
                            "原转存尚未确认，请核对 115 接收记录与目录",
                            False,
                            TaskState.PENDING_TRANSFER,
                        )
                        return None
        checks_exhausted = (
            int(transfer.get("receive_check_count") or 0) >= TRANSFER_RECEIVE_MAX_CHECKS
        )
        if (deadline_expired or checks_exhausted) and (not discovered):
            self.store.update_transfer(
                transfer["id"],
                state="failed",
                receive_phase="timed_out",
                failure_code="transfer_timeout",
            )
            self.store.fail(
                task["id"],
                "transfer",
                "transfer_timeout",
                f"115 {completion_term} 90 分钟内未完成，未确认文件进入临时目录",
                False,
                TaskState.PENDING_TRANSFER,
            )
            return None
        previous = transfer.get("discovered_files") or []
        same_sizes = bool(discovered) and self.dependencies.file_sizes(
            discovered
        ) == self.dependencies.file_sizes(previous)
        stable = int(transfer.get("stable_observations") or 0) + 1 if same_sizes else 0
        phase = transfer.get("receive_phase") or "submitted"
        if discovered and (not previous) and (phase != "discovered"):
            self.store.transition(
                task["id"], TaskState.TRANSFERRING, "transfer", "已发现文件，正在确认文件稳定"
            )
            phase = "discovered"
        if stable >= 2:
            phase = "completed"
        transfer = self.store.update_transfer(
            transfer["id"],
            discovered_files=discovered,
            stable_observations=stable,
            last_checked_at=iso(),
            receive_phase=phase,
            state="completed" if stable >= 2 else "transferring",
            submit_result=submit_result,
        )
        if transfer["state"] != "completed":
            delay = (
                TRANSFER_STABILITY_POLL_SECONDS
                if discovered
                else TRANSFER_DISCOVERY_POLL_SECONDS
            )
            self.store.release(task["id"], utcnow() + timedelta(seconds=delay))
            return None
        return transfer

    async def _settle_transfer(self, task: dict, transfer: dict, completion_term: str) -> None:
        if task["media_kind"] == "tv":
            self._delivery_context(task)
            from app.services.episode_identity.execution_files import settle_received_files_async

            def checkpoint() -> None:
                current = self.store.get_task(task["id"])
                settled = (
                    current["state"] == "pending_organize"
                    or current["state"] == "failed"
                    and current.get("failure_code")
                    in {"file_identity_unconfirmed", "file_target_conflict"}
                )
                if (current["state"] != "transferring" and not settled) or current.get(
                    "delivery_hold_reason"
                ):
                    raise DeliveryContextError("delivery_task_inactive")

            await settle_received_files_async(self.conn, task["id"], checkpoint)
            return
        selected = self.dependencies.select_file(
            task, transfer.get("discovered_files") or [], transfer
        )
        if not selected:
            self._fail_unmatched_transfer(task, transfer, completion_term)
            return
        self.store.transition(
            task["id"],
            TaskState.PENDING_ORGANIZE,
            "transfer",
            f"{completion_term}完成，已找到匹配文件",
            {
                "cloud_file_id": selected["id"],
                "pickcode": selected.get("pickcode"),
                "cloud_path": selected["path"],
                "attempt_count": 0,
            },
            utcnow(),
        )

    # 走完一个临时目录最多展开这么多层子目录。每展开一层就是一次 115 读，
    # 调高它是拿风控换深度，所以上限不动——但走没走完必须说出来。
    SNAPSHOT_MAX_DIRECTORIES = 20

    async def _confirm_batch(self, task, transfer, client, binding) -> bool:
        checks = int(transfer.get("receive_check_count") or 0)
        delay = 30 if not checks or transfer.get("discovered_files") else min(300,60*2**min(3,checks-1))
        last = parse_iso(transfer.get("last_checked_at"))
        if last and last+timedelta(seconds=delay)>utcnow():
            self.store.release(task["id"],last+timedelta(seconds=delay))
            return False
        try:
            state, files, due = await acquisition.observe(client, transfer, binding)
        except (ValueError, FileNotFoundError):
            state, files, due = "incomplete", [], None
        current=self.store.get_task(task["id"])
        if current["state"]!="transferring" or current.get("delivery_hold_reason") or current["transfer_job_id"]!=transfer["id"]:
            return False
        self._delivery_context(current)
        if due:
            with write_transaction(self.conn):
                acquisition.preserve_provider_deadline(self.conn, transfer, due)
            latest = self.store.get_transfer(transfer["id"])
            if not self._defer_provider_poll(current, latest):
                self.store.release(task["id"], parse_iso(due))
            return False
        deadline = parse_iso(transfer.get("deadline_at"))
        evidence = dict(transfer["submit_result"])
        # A poll already in flight can deliver the second verified sample at the deadline.
        verified = state == "verified" and bool(files)
        complete = verified and bool(evidence.get("verifiedSample")) and files == transfer.get("discovered_files")
        evidence.update(verifiedSample=verified, snapshotTruncated=False, observation=state)
        if state in {"conflict", "failed"} or (not complete and deadline and utcnow() >= deadline):
            message = {"conflict": "原请求与接收记录不一致", "failed": "115 返回原请求失败"}.get(
                state, "核查超时，尚未确认原请求或文件")
            now = iso()
            with self.conn:
                saved = self.conn.execute("""UPDATE transfer_job SET state='failed',receive_phase='failed',
                    failure_code='provider_unconfirmed',last_checked_at=?,updated_at=?,
                    receive_check_count=coalesce(receive_check_count,0)+1,submit_result_json=?,
                    discovered_files_json=CASE WHEN ? THEN ? ELSE discovered_files_json END
                    WHERE id=? AND state IN ('submitting', 'transferring') AND updated_at=?""",
                    (now, now, json.dumps(evidence), verified, json.dumps(files), transfer["id"], transfer["updated_at"]))
            if saved.rowcount:
                self.store.fail(task["id"], "transfer", "provider_unconfirmed",
                                message + "，未重复提交", False, TaskState.PENDING_TRANSFER)
            else:
                self.store.release(task["id"], utcnow() + timedelta(seconds=30))
            return False
        now=iso()
        next_state = (
            "completed"
            if complete
            else ("transferring" if (files or transfer["state"] == "transferring") else "submitting")
        )
        next_receive_state = (
            "completed"
            if complete
            else ("pending" if (files or transfer["state"] == "transferring") else transfer.get("provider_receive_state"))
        )
        with self.conn:
            updated=self.conn.execute("""UPDATE transfer_job SET state=?,receive_phase=?,last_checked_at=?,
                receive_check_count=coalesce(receive_check_count,0)+1,stable_observations=?,discovered_files_json=?,
                submit_result_json=?,updated_at=?,provider_receive_state=?
                WHERE id=? AND state IN ('submitting', 'transferring') AND updated_at=?""",
                (next_state,"completed" if complete else "discovered" if files else "waiting_confirmation",
                 now,int(complete),json.dumps(files),json.dumps(evidence),now,next_receive_state,
                 transfer["id"],transfer["updated_at"]))
            if updated.rowcount and complete:
                if "legacy" not in binding.keys():
                    acquisition.register_files(self.conn, transfer, files)
                return True
        self.store.release(task["id"],utcnow()+timedelta(seconds=30 if files else min(300,60*2**min(3,checks))))
        return False

    async def _snapshot_temp(
        self, client: Pan115Client, target_dir: Optional[str] = None
    ) -> "TempSnapshot":
        root = str(target_dir or self.config.tempDir or "").strip()
        if not root:
            raise ValueError("未选择 115 临时目录")
        queue = [root]
        files: List[Dict[str, Any]] = []
        directories: Dict[str, str] = {}
        expanded = 0
        while queue and expanded < self.SNAPSHOT_MAX_DIRECTORIES:
            path = queue.pop(0)
            expanded += 1
            for item in await client.list(path, strict=True, fresh=True):
                if item.is_directory:
                    directories[str(item.id)] = item.path
                    queue.append(item.path)
                else:
                    files.append(
                        {
                            "id": item.id,
                            "name": item.name,
                            "path": item.path,
                            "size": int(item.size),
                            "pickcode": item.pickcode,
                        }
                    )
        # 队列还剩东西就是没走完。原来这里直接 return，漏掉的文件后面表现为
        # 「未找到匹配文件」，看不出是包里真没有还是根本没读到那一层。
        return TempSnapshot(files, bool(queue), directories)

    async def _recover_duplicate_received_files(
        self,
        task: Dict[str, Any],
        client: Pan115Client,
        transfer: Dict[str, Any],
        target_dir: str,
    ) -> List[Dict[str, Any]]:
        """Reconcile a provider-level duplicate without submitting again.

        115 error 4100024 means the share was already received.  The normal
        directory walk can miss a file when the provider placed it in a nested
        folder or the receive history is delayed, so perform one bounded,
        title-scoped read in the configured temporary directory.  This uses
        the same guarded client and never searches the entire cloud account.
        """
        submit_result = dict(transfer.get("submit_result") or {})
        marker = parse_iso(submit_result.get("duplicateSearchAt"))
        now = utcnow()
        root = Path(target_dir)
        query = str(task.get("title") or "").strip()
        if not root.is_absolute() or not query:
            return []
        if marker and (now - marker).total_seconds() < 600:
            # A title search is throttled, but its hits still need independent
            # size observations. Only reread the specific files below this root.
            parents: dict[Path, set[str]] = {}
            for row in transfer.get("discovered_files") or []:
                known_path = Path(row["path"])
                if root in known_path.parents and ".." not in known_path.parts:
                    parents.setdefault(known_path.parent, set()).add(str(row["id"]))
            results: list[CloudFile] = []
            for parent, ids in parents.items():
                try:
                    entries = await client.list(str(parent), strict=True, fresh=True)
                except FileNotFoundError:
                    continue
                results.extend(item for item in entries if str(item.id) in ids)
        else:
            submit_result["duplicateSearchAt"] = iso(now)
            self.store.update_transfer(transfer["id"], submit_result=submit_result)
            try:
                results = await client.search(query, path=target_dir)
            except Exception as exc:
                submit_result["duplicateSearchStatus"] = "error"
                self.store.update_transfer(transfer["id"], submit_result=submit_result)
                logger.warning(
                    "duplicate receive reconciliation search failed (%s)", type(exc).__name__
                )
                return []
            submit_result["duplicateSearchStatus"] = "ok"
            submit_result["duplicateSearchResultCount"] = len(results)
        normalized_query = normalize_title(query)
        recovered: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for item in results:
            if item.is_directory or Path(item.name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            path = str(item.path or "")
            if root not in Path(path).parents or ".." in Path(path).parts:
                continue
            if normalized_query and normalized_query not in normalize_title(path):
                continue
            if item.id in seen:
                continue
            seen.add(item.id)
            recovered.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "path": path,
                    "size": int(item.size),
                    "pickcode": item.pickcode,
                }
            )
        if recovered:
            logger.info("duplicate receive reconciliation found %d files", len(recovered))
        submit_result["duplicateSearchMatchedCount"] = len(recovered)
        self.store.update_transfer(transfer["id"], submit_result=submit_result)
        return recovered

    def _completed_transfer_answers(
        self,
        task: Dict[str, Any],
        url: str,
        drive_id: str,
        *,
        target_dir: str | None = None,
    ) -> Tuple[bool, Optional[str]]:
        """Whether a receive already finished still holds a file for this task,
        and which one of them does.

        A season pack is received once and read many times, so reusing the
        finished record is the point: a sibling episode takes its own file
        out of it without asking 115 for the pack again.

        What must not be reused is a record whose file list was taken before
        this episode existed.  The pack has grown since, the old snapshot has
        nothing to offer, and the task would be told "转存进行中" -- while no
        request was made at all -- and then fail on a search of files that
        belong to other episodes.  Retrying lands on the same record, so the
        loop never breaks on its own.  Answering False here sends the task
        past the finished record to a fresh receive that really reaches 115.

        Everything read here is local: the transfer row and the file list it
        already stored.  No provider call is made to decide this.
        """
        finished = self.store.completed_transfers_for(
            url,
            drive_id,
            target_dir or self.dependencies.target_directory(task),
        )
        if not finished:
            return True, None
        # 一个分享可以被收进来不止一次，最新的那次未必是最全的：人挑着补一集
        # 时收的是窄的一条。只问最新的，整包那次就白收了——任务听到「没有现成
        # 的」，转头又去敲一次 115，收回来的还是别人的文件。
        for transfer in finished:
            if self.dependencies.select_file(
                task,
                transfer.get("discovered_files") or [],
                transfer,
            ):
                return True, transfer["id"]
        return False, None

    def _fail_unmatched_transfer(
        self,
        task: Dict[str, Any],
        transfer: Dict[str, Any],
        completion_term: str,
    ) -> None:
        """转存回来一集也对不上——说清楚为什么，并且别再选中同一份包。

        原来只有一句「未找到与本任务季集明确匹配的视频文件」。真实场景里最常见
        的原因是季号错配：发布组按自己的编号切包（第 3 季），TMDB 那边只有一季
        200 集，标题里又不写季号，于是解析兜底记成第 1 季，第 1 季的订阅照单全
        收。界面上看不出这一层，人只能一遍遍重试同一份错包。
        """

        detail = f"{completion_term}完成后，未找到与本任务季集明确匹配的视频文件"
        truncated = bool((transfer.get("submit_result") or {}).get("snapshotTruncated"))
        observed = self.dependencies.observed_wrong_season(
            task, transfer.get("discovered_files") or []
        )
        if observed:
            season, episodes = observed
            detail = (
                f"{completion_term}完成后，包里是第 {season} 季"
                f"（{season_line(season, episodes)}），"
                f"本任务要第 {int(task['season'] or 0)} 季"
                f"第 {int(task['episode'] or 0)} 集"
            )
            share_hash = transfer.get("share_hash") or (
                resource_share_hash(transfer["url"]) if transfer.get("url") else None
            )
            if share_hash:
                try:
                    self.resources.record_observed_season(
                        str(share_hash), {season: episodes}, detail
                    )
                except Exception:
                    # 写不回去只是「下次还会再选中它」，不该把这条任务的失败
                    # 原因换成一句资源库的报错。
                    logger.exception("记录资源实际季号失败：%s", task["id"])
        if truncated:
            # 「没找到」和「没读完」是两回事。目录展开撞了上限，包里可能还有
            # 没读到的一层——不说出来，人只会当成这份包不对，白换一个源。
            detail += (
                f"（临时目录层级超过 {self.SNAPSHOT_MAX_DIRECTORIES} 层，"
                "只走了前面这些，可能有文件没读到）"
            )
        self.store.fail(
            task["id"],
            "transfer",
            "file_not_matched",
            f"{detail}。可在这一集里指认包中的文件，或重试换个源",
            True,
            TaskState.PENDING_SEARCH,
        )

"""Resume a completed receive without another provider submission."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
import json
from datetime import datetime
from pathlib import PurePosixPath
import sqlite3
from app.application.acquisition import physical_root
from typing import Any

from app.application.pipeline_delivery_context import (
    DeliveryContextError, FrozenDeliveryContext, FrozenDeliveryContextV2, frozen_episode_output, output_task_projection,
)
from app.application.held_transfer import (
    held_file_review, replacement_context, retire_held_task, verify_inherited_absence,
)
from app.application.completed_transfer_adoption import CompletedTransferAdoption
from app.application.completed_transfer_manifest import RecoveryDrive, verify_completed_manifest
from app.contracts.episode_identity import SourceClaim, digest
from app.contracts.episode_source import ObservedFileMatch, OriginalFileObservation
from app.domain import TaskState, resource_share_hash
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.repositories import write_transaction
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL, subscription_wants_task
from app.services.episode_identity.confirmed_pack import pinned_pack, validate_alternate
from app.services.episode_identity.season_guard import CROSS_SEASON
from app.services.library_inventory import FilesystemLibrary
from app.services.organizer import VIDEO_EXTENSIONS
from app.services.pan115 import OfflineTaskReviewError, Pan115DirectoryError
from app.services.pan115_guard import (
    Pan115CircuitOpenError, Pan115CredentialError, Pan115PermanentError,
    Pan115RiskError, Pan115TransientError,
)


Row = dict[str, Any]
PRIOR_ACQUISITION = "identity_prior_acquisition_requires_reconciliation"
FILE_REVIEW_FAILURES = ("file_not_matched", "file_identity_unconfirmed", "file_target_conflict")
NUMBERING_WARNING = "原转存季号与入库编号冲突，请先核对剧集映射"
_manifest_checks: set[str] = set()


def replacement_target_present(conn: sqlite3.Connection, task: Row, context: FrozenDeliveryContext) -> bool:
    output = output_task_projection(task, context)
    library = FilesystemLibrary(conn, context.root_id, context.binding_version, context.local_root)
    _, files = library.verified_media_snapshot("tv", output["tmdb_id"])
    return any((item["season"], item["episode"]) == (output["season"], output["episode"]) for item in files)


@dataclass(frozen=True)
class RecoveryReview:
    task_id: str
    task_version: str
    transfer_id: str | None
    transfer_version: str | None
    status: str
    reason: str
    reason_code: str
    suggested_file_id: str | None = None
    local_asset_id: str | None = None
    local_asset_version_id: str | None = None
    can_replace_source: bool = False
    can_recheck_files: bool = False
    confirmable_file_ids: list[str] | None = None
    confirmed_packs: list[dict[str, str | bool]] = field(default_factory=list)
    file_check_outcome: dict | None = None


@dataclass(frozen=True)
class RecoveryRemoteCheck:
    status: str
    reason: str
    file_count: int
    directory_count: int
    truncated: bool
    matched_file_id: str | None = None
    matched_file_name: str | None = None
    provider_submission_confirmed: bool = False
    reuse_token: str | None = None


@dataclass(frozen=True)
class PriorFileProof:
    task_version: str
    transfer_id: str
    transfer_version: str
    request_sha256: str
    drive_id: str
    claim: SourceClaim
    dependency_sha256: str
    original_file: OriginalFileObservation
    file: Row = field(repr=False)
    parent_cid: str | None = None

    def token(self, task_id: str, placeholder: tuple[str, ...]) -> str:
        return digest(["prior-download-reuse-v1", task_id, placeholder, asdict(self)])


def isolated_historical_pack(binding: Row, transfer: Row, listed: list[Row]) -> bool:
    from app.application.acquisition import batch_path
    try:
        expected = json.loads(binding["expected_json"])
        return bool(
            binding["transfer_id"]==transfer["id"] and binding["drive_id"]==transfer["drive_id"]
            and binding["work_root"]==transfer["target_dir"]
            and binding["path"]==batch_path(transfer["target_dir"],transfer["id"])
            and bool(binding["cid"]) and binding["cid"]==transfer["provider_target_cid"]
            and datetime.fromisoformat(binding["created_at"])<=datetime.fromisoformat(transfer["submitted_at"])
            and expected and Counter(map(tuple,expected))==Counter((row["name"],row["size"]) for row in listed)
        )
    except (ValueError,TypeError,KeyError,IndexError):
        return False


def historical_pack_member(
    original: SourceClaim, current: SourceClaim, findings: Sequence[ObservedFileMatch], episode_id: str,
) -> OriginalFileObservation | None:
    """Select one unused file only from an unambiguous frozen received pack."""
    if (
        original.excluded or current.excluded or original.series_id != current.series_id
        or original.season != current.season or len(current.episodes) != 1
        or current.episodes[0] not in original.episodes
    ):
        return None
    videos = [match for match in findings if match.reason != "not_a_video"]
    if not videos or any(
        match.state != "resolved" or len(match.episode_ids) != 1
        or match.file.size is None or match.file.size <= 0
        for match in videos
    ):
        return None
    # Duplicate versions or ambiguous naming in the original directory must
    # never let selecting one new episode silently choose a different file.
    if (
        len({match.episode_ids[0] for match in videos}) != len(videos)
        or len({match.file.file_id for match in videos}) != len(videos)
    ):
        return None
    found = [match.file for match in videos if match.episode_ids == (episode_id,)]
    return found[0] if len(found) == 1 else None


def _proof(item: Row) -> Row:
    path = item.get("path")
    name = item.get("name")
    if (
        not isinstance(path, str) or not path.startswith("/")
        or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts
        or "\\" in path or "\x00" in path
        or not isinstance(name, str) or PurePosixPath(path).name != name
        or PurePosixPath(name).suffix.lower() not in VIDEO_EXTENSIONS
        or not isinstance(item.get("id"), str) or not item["id"]
        or type(item.get("size")) is not int or item["size"] <= 0
        or not isinstance(item.get("pickcode"), str) or not item["pickcode"].strip()
    ):
        raise ValueError("原文件证据不完整，请重新核对转存结果")
    return {key: item[key] for key in ("id", "name", "path", "size", "pickcode")}


async def verify_source(client: RecoveryDrive, source: Row, *, parent_cid: str | None = None) -> None:
    # This client belongs to the application's account coordinator. Never
    # construct a second provider loop or use a cached listing as current proof.
    try:
        parent = str(PurePosixPath(source["path"]).parent)
        if parent_cid is None:
            files = await client.list(parent, strict=True, fresh=True, max_items=20001)
        else:
            reader = getattr(client, "list_bound_directory", None)
            if reader is None:
                raise ValueError("无法按原批次目录核对文件")
            files = await reader(parent, parent_cid, max_items=20001)
            if any(item.parent_id != parent_cid for item in files):
                raise ValueError("文件不在原批次目录，请重新核对")
    except FileNotFoundError:
        raise ValueError("原文件目录已不存在，请核对云盘结果") from None
    if len(files) > 20000:
        raise ValueError("原文件目录达到核对上限，请缩小范围后核对")
    matching = [item for item in files if item.id == source["id"] and not item.is_directory]
    if len(matching) != 1:
        raise ValueError("原文件已不存在或位置发生变化，请核对云盘结果")
    item = matching[0]
    actual = {"id": item.id, "name": item.name, "path": item.path,
              "size": item.size, "pickcode": item.pickcode}
    if _proof(actual) != source:
        raise ValueError("原文件内容或身份已变化，请重新核对")


async def verify_recovered_source(conn: sqlite3.Connection, task: Row, client: RecoveryDrive) -> None:
    """Check before the first organizer write; its own journal handles resumes."""
    row = conn.execute("SELECT * FROM completed_transfer_recovery WHERE task_id=?", (task["id"],)).fetchone()
    if row is None or task.get("organizer_intent_json"):
        return
    source = json.loads(row["source_json"])
    parent_cid = source.pop("parent_cid", None)
    if (
        task.get("transfer_job_id") != row["transfer_id"]
        or task.get("cloud_drive_id") != row["drive_id"]
        or task.get("cloud_file_id") != source["id"]
        or task.get("cloud_path") != source["path"]
        or task.get("pickcode") != source["pickcode"]
    ):
        raise ValueError("恢复后的任务已变化，请核对原文件")
    await verify_source(client, source, parent_cid=parent_cid)


class CompletedTransferRecovery:
    def __init__(
        self, store: PipelineStore,
        context: Callable[[Row], FrozenDeliveryContext],
        select: Callable[[Row, Sequence[Row], Row | None], Row | None],
        drive: Callable[[str], tuple[Row, RecoveryDrive]],
    ):
        self.store, self.conn = store, store.conn
        self.context, self.select, self.drive = context, select, drive

    @property
    def local_adoption(self) -> CompletedTransferAdoption:
        return CompletedTransferAdoption(self.store,self._file_confirmation_state,_proof)

    def _state(self, task_id: str, *, held: FrozenDeliveryContextV2 | None = None) -> tuple[Row, Row, FrozenDeliveryContext]:
        task = self.store.get_task(task_id)
        if held is not None:
            if not held_file_review(task):
                raise ValueError("原任务状态已变化，请重新核对")
        elif task["state"] != "failed" or task.get("failure_code") not in FILE_REVIEW_FAILURES:
            raise ValueError("任务当前不在原转存文件恢复边界")
        if (held is None and task.get("delivery_hold_reason")) or task.get("history_hidden_at"):
            raise ValueError("任务已暂停或归档，请先核对后恢复")
        lease = parse_iso(task.get("lease_until"))
        if lease and lease > utcnow():
            raise ValueError("任务正在处理，请稍后再试")
        subscription = self.conn.execute(
            "SELECT enabled,archived_at FROM subscription WHERE id=?", (task["subscription_id"],),
        ).fetchone()
        if subscription is None or not subscription["enabled"] or subscription["archived_at"]:
            raise ValueError("订阅已暂停或归档，请先恢复订阅")
        if not subscription_wants_task(self.conn, task_id):
            raise ValueError("本集已不在当前订阅范围内或正在重新核对")
        context = held or self.context(task)
        if task.get('failure_code') == 'file_target_conflict' and not isinstance(context, FrozenDeliveryContextV2):
            raise ValueError('该任务缺少可核对的原始剧集身份')
        if not task.get("transfer_job_id"):
            raise ValueError("没有原转存结果可以恢复")
        transfer = self.store.get_transfer(task["transfer_job_id"])
        if transfer["state"] != "completed" or transfer.get("receive_phase") != "completed":
            raise ValueError("原转存结果尚未确认完成，不能恢复")
        if transfer["drive_id"] != context.drive_id or transfer["target_dir"] != context.transfer_target_dir:
            raise ValueError("原转存账号或目标目录与冻结配置不一致")
        if task.get("cloud_drive_id") not in {None, context.drive_id}:
            raise ValueError("任务云盘来源已变化")
        if not task.get("delivery_reservation_id"):
            raise ValueError("缺少原转存预留证据，请先核对")
        if task.get("delivery_reservation_id"):
            reservation = self.conn.execute(
                """SELECT r.*,c.state AS claim_state,c.updated_at AS claim_updated_at FROM delivery_reservation r
                   JOIN delivery_reservation_claim c ON c.reservation_id=r.id AND c.task_id=?
                   WHERE r.id=?""", (task_id, task["delivery_reservation_id"]),
            ).fetchone()
            if (reservation is None or reservation["phase"] != "completed"
                    or reservation["claim_state"] != "active"
                    or reservation["transfer_job_id"] != transfer["id"]
                    or reservation["drive_id"] != context.drive_id
                    or reservation["root_id"] != context.root_id
                    or reservation["binding_version"] != context.binding_version):
                raise ValueError("原转存预留未完成或归属不一致，请先核对")
            reservation_lease = parse_iso(reservation["lease_until"])
            if reservation_lease and reservation_lease > utcnow():
                raise ValueError("转存预留仍在处理，请稍后再试")
            task["_recovery_reservation_version"] = (
                reservation["updated_at"], reservation["attempt_generation"],
                reservation["owner_task_id"], reservation["claim_updated_at"],
            )
        return task, transfer, context

    def related_file_tasks(self, transfer_id: str) -> list[Row]:
        """List active file reviews backed by the same completed receive and claims."""
        rows = self.conn.execute(f"""
            SELECT pipeline_task.id, pipeline_task.subscription_id, pipeline_task.title, pipeline_task.media_kind, pipeline_task.tmdb_id,
                   pipeline_task.season, pipeline_task.episode, pipeline_task.delivery_context_json
              FROM transfer_job
              JOIN delivery_reservation reservation ON reservation.transfer_job_id=transfer_job.id
              JOIN delivery_reservation_claim claim ON claim.reservation_id=reservation.id AND claim.state='active'
              JOIN pipeline_task ON pipeline_task.id=claim.task_id
                 AND pipeline_task.transfer_job_id=transfer_job.id
                 AND pipeline_task.delivery_reservation_id=reservation.id
             WHERE transfer_job.id=? AND transfer_job.state='completed' AND transfer_job.receive_phase='completed'
               AND reservation.phase='completed' AND reservation.drive_id=transfer_job.drive_id
               AND pipeline_task.state='failed' AND pipeline_task.failure_code IN (?,?,?)
               AND pipeline_task.completion_policy='asset_delivery_v1'
               AND pipeline_task.history_hidden_at IS NULL
               AND pipeline_task.delivery_hold_reason IS NULL AND pipeline_task.episode_hold_reason IS NULL
               AND {ACTIVE_SUBSCRIPTION_SQL}
             ORDER BY pipeline_task.title, pipeline_task.season, pipeline_task.episode, pipeline_task.id
        """, (transfer_id, *FILE_REVIEW_FAILURES))
        tasks = []
        for row in rows:
            item = {key: row[key] for key in ("subscription_id", "title", "season", "episode")}
            item["task_id"] = row["id"]
            if (output := frozen_episode_output(dict(row))) is not None:
                item["episodeOutput"] = output
            tasks.append(item)
        return tasks

    def _held_replacement(self, task: Row) -> tuple[Row, Row, FrozenDeliveryContext]:
        old, fresh = replacement_context(self.store, task)
        task, transfer, _ = self._state(task["id"], held=old)
        self._require_replaceable(task, transfer, old)
        return task, transfer, fresh

    def _cutover_owner(self, task_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM episode_cutover_owner WHERE task_id=?", (task_id,),
        ).fetchone() is not None

    def review(self, task_id: str) -> RecoveryReview:
        task = self.store.get_task(task_id)
        common = (task_id, task["updated_at"], task.get("transfer_job_id"), None)
        if task.get("failure_code") == "season_unknown":
            return RecoveryReview(*common, "choose_source", "季号或作品证据不足，请选择正确来源", "season_unknown")
        if task.get("failure_code") == PRIOR_ACQUISITION:
            return RecoveryReview(
                task_id, task["updated_at"], None, None, "reconcile",
                "同一来源已有历史获取。只核对原请求和文件，不会重新提交。", PRIOR_ACQUISITION,
            )
        if task.get("failure_code") == "transfer_timeout":
            return RecoveryReview(*common, "reconcile", "先核对原下载与目标目录，不要重复提交转存", "transfer_timeout")
        if held_file_review(task):
            from app.services.filesystem_catalog.query import CatalogQuery
            from app.contracts.episode_identity import EpisodeIdentityError
            from app.services.library_inventory import InventoryUnavailable
            try:
                with CatalogQuery(self.conn).snapshot():
                    task, transfer, _ = self._held_replacement(self.store.get_task(task_id))
                    return RecoveryReview(task_id, task["updated_at"], transfer["id"], transfer["updated_at"],
                        "blocked", "原转存清单不含本集，可保留原记录并换源补集", "held_transfer_missing",
                        can_replace_source=True)
            except (DeliveryContextError, EpisodeIdentityError, InventoryUnavailable, KeyError):
                return RecoveryReview(*common, "blocked", "目录、库存或原转存证据待核对，暂不能换源", "held_transfer_unverified")
            except ValueError as exc:
                return RecoveryReview(*common, "blocked", str(exc), "held_transfer_unverified")
        try:
            task, transfer, context = self._state(task_id)
            common = (task_id, task["updated_at"], transfer["id"], transfer["updated_at"])
            if self._needs_manifest_recheck(task, transfer, context):
                can_recheck = self._can_recheck_manifest(task, transfer, context)
                return RecoveryReview(
                    *common, "blocked",
                    "原转存文件清单不完整，请核对原下载" if can_recheck else "缺少原下载记录，请先核对原转存",
                    "manifest_truncated", can_recheck_files=can_recheck,
                    file_check_outcome=self._file_check_outcome(transfer["id"], transfer["updated_at"]),
                )
            chosen = self.select(task, transfer.get("discovered_files") or [], transfer)
            if chosen is None:
                if isinstance(context, FrozenDeliveryContextV2):
                    from app.services.episode_identity.execution_files import received_numbering_conflict
                    if received_numbering_conflict(self.conn, task, transfer):
                        return RecoveryReview(*common, "blocked", NUMBERING_WARNING, CROSS_SEASON,
                            confirmed_packs=self._confirmed_pack_options(task, transfer, context))
                replaceable = self._can_replace_source(task, transfer, context)
                eligible = None
                if isinstance(context, FrozenDeliveryContextV2):
                    from app.services.episode_identity.execution_files import _preview_received_files

                    preview = _preview_received_files(self.conn, task, transfer, files=transfer.get("discovered_files") or [])
                    if preview is not None:
                        eligible = [m.file.file_id for m in preview[1]
                                    if m.state == "resolved" and m.episode_ids == (preview[0],)]
                    if eligible == []:
                        return RecoveryReview(
                            *common, "blocked",
                            "本批没有本集，可保留原记录并换源补集" if replaceable else "没有可确认的本集文件，请核对原始清单和集号",
                            "no_matching_file", can_replace_source=replaceable, confirmable_file_ids=[],
                        )
                if replaceable and self._cutover_owner(task_id):
                    return RecoveryReview(*common, "blocked", "原转存清单不含本集，可保留原记录并换源补集",
                                          "held_transfer_missing", can_replace_source=True)
                return RecoveryReview(
                    *common, "choose_file", "未找到唯一对应本集的文件，请核对原转存", "file_ambiguous",
                    can_replace_source=replaceable, confirmable_file_ids=eligible,
                )
            _proof(chosen)
            candidate = self.local_adoption.candidate(task,context)
            if candidate is not None:
                return RecoveryReview(*common,'adopt_existing',
                    '库存已有对应文件，可核验原转存身份并收编，不再移动或交付文件','local_asset_present',
                    chosen['id'],candidate['asset_id'],candidate['asset_version_id'])
            return RecoveryReview(*common, "ready", "可复用原转存文件；恢复前会重新核对文件", "matched", chosen["id"],
                                  confirmable_file_ids=[chosen["id"]] if isinstance(context, FrozenDeliveryContextV2) else None)
        except (ValueError, KeyError) as exc:
            code = exc.code if isinstance(exc, DeliveryContextError) else "recovery_blocked"
            reason = "冻结目录、账号或密钥已变化，请先核对" if isinstance(exc, DeliveryContextError) else str(exc)
            return RecoveryReview(*common, "blocked", reason, code)

    @staticmethod
    def _needs_manifest_recheck(task: Row, transfer: Row, context: FrozenDeliveryContext) -> bool:
        return (
            isinstance(context, FrozenDeliveryContextV2)
            and task.get("failure_code") in {"file_identity_unconfirmed", "file_target_conflict"}
            and transfer.get("transfer_type") in {"magnet", "ed2k"}
            and (transfer.get("submit_result") or {}).get("snapshotTruncated") is True
        )

    def _file_confirmation_state(self, task_id: str, file_id: str) -> tuple[Row, Row, FrozenDeliveryContext]:
        task, transfer, context = self._state(task_id)
        if self._needs_manifest_recheck(task, transfer, context):
            raise ValueError("原转存文件清单不完整，请核对原下载后再指认")
        if isinstance(context, FrozenDeliveryContextV2):
            from app.services.episode_identity.execution_files import received_numbering_conflict
            if received_numbering_conflict(self.conn, task, transfer, file_id=file_id):
                raise ValueError(NUMBERING_WARNING)
            from app.services.episode_identity.execution_files import _preview_received_files
            preview = _preview_received_files(self.conn, task, transfer, files=transfer.get("discovered_files") or [])
            if preview is not None and not any(
                m.file.file_id == file_id and m.state == "resolved" and m.episode_ids == (preview[0],)
                for m in preview[1]
            ):
                from app.contracts.episode_identity import EpisodeIdentityError
                raise EpisodeIdentityError("original_file_target_unconfirmed")
        return task, transfer, context

    def _can_recheck_manifest(self, task: Row, transfer: Row, context: FrozenDeliveryContext) -> bool:
        return (
            self._needs_manifest_recheck(task, transfer, context)
            and all(transfer.get(field) for field in ("provider_receive_id", "provider_target_cid", "submitted_at"))
            and not task.get("episode_hold_reason")
            and subscription_wants_task(self.conn, task["id"])
        )

    def _manifest_transfer(self, task: Row, transfer: Row) -> None:
        from app.services.episode_identity.execution_files import original_received_transfer
        from app.services.episode_identity.submission import received_submission

        own_snapshot = not self.conn.in_transaction
        if own_snapshot:
            self.conn.execute("BEGIN")
        try:
            original = original_received_transfer(self.conn, task)
            if original["updated_at"] != transfer["updated_at"]:
                raise ValueError("原转存已变化，请刷新后重新核对")
            _, submission = received_submission(self.conn, original, task["id"])
            if submission.selected_file_ids:
                raise ValueError("原下载只选取了部分文件，无法补齐整包清单")
        finally:
            if own_snapshot:
                self.conn.rollback()

    def _file_check_outcome(self, transfer_id: str, version: str) -> dict | None:
        row = self.conn.execute(
            """SELECT status, provider_status, reason, checked_at, attempts, finished
               FROM transfer_file_review_outcome WHERE transfer_job_id=? AND transfer_version=?""",
            (transfer_id, version),
        ).fetchone()
        return {**dict(row), "finished": bool(row["finished"])} if row is not None else None

    def _record_file_check_outcome(
        self, transfer_id: str, version: str, status: str, reason: str, provider_status: str | None = None,
    ) -> None:
        with write_transaction(self.conn):
            # A newer original manifest must not inherit failed checks from
            # an earlier generation; these rows never become provider facts.
            current = self.conn.execute("SELECT updated_at FROM transfer_job WHERE id=?", (transfer_id,)).fetchone()
            if current is None or current["updated_at"] != version:
                return
            previous = self._file_check_outcome(transfer_id, version)
            attempts = (previous["attempts"] if previous else 0) + 1
            finished = status in {"failed", "unknown"} or attempts >= 3
            self.conn.execute(
                """INSERT INTO transfer_file_review_outcome(
                    transfer_job_id, transfer_version, attempts, status, provider_status, reason, checked_at, finished
                ) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(transfer_job_id) DO UPDATE SET
                    transfer_version=excluded.transfer_version, attempts=excluded.attempts, status=excluded.status,
                    provider_status=excluded.provider_status, reason=excluded.reason,
                    checked_at=excluded.checked_at, finished=excluded.finished""",
                (transfer_id, version, attempts, status, provider_status, reason, iso(), int(finished)),
            )

    async def recheck_manifest(self, task_id: str, *, task_version: str, transfer_version: str) -> None:
        task, transfer, context = self._state(task_id)
        recorded = transfer.get("submit_result") or {}
        previous = recorded.get("fileRecheck") or {}
        if task["updated_at"] != task_version:
            raise ValueError("任务已变化，请刷新后重新核对")
        if (previous.get("checkedAt") == transfer["updated_at"]
                and transfer_version in {transfer["updated_at"], previous.get("transferVersion")}):
            return
        if transfer["updated_at"] != transfer_version:
            raise ValueError("原转存已变化，请刷新后重新核对")
        if not self._can_recheck_manifest(task, transfer, context):
            raise ValueError("缺少可核对的已完成原下载或文件清单无需补齐")
        self._manifest_transfer(task, transfer)
        transfer_id = transfer["id"]
        if transfer_id in _manifest_checks:
            raise ValueError("同一笔原转存正在核对，请稍后刷新")
        _manifest_checks.add(transfer_id)
        try:
            _, client = self.drive(context.drive_id)
            try:
                async with asyncio.timeout(90):
                    output, files = await verify_completed_manifest(client, {**transfer,"target_dir":physical_root(self.conn,transfer)})
            except OfflineTaskReviewError as exc:
                self._record_file_check_outcome(transfer_id, transfer_version, exc.status, str(exc), exc.provider_status)
                raise
            except TimeoutError:
                reason = "原转存核对超时，未取得完整清单"
                self._record_file_check_outcome(transfer_id, transfer_version, "temporary", reason)
                raise ValueError(reason) from None
            except (Pan115CircuitOpenError, Pan115RiskError, Pan115TransientError):
                self._record_file_check_outcome(transfer_id, transfer_version, "temporary", "115 暂时无法核对")
                raise
            except (Pan115CredentialError, Pan115PermanentError, Pan115DirectoryError):
                self._record_file_check_outcome(transfer_id, transfer_version, "unknown", "115 登录或原目录无法核对")
                raise
            except ValueError as exc:
                self._record_file_check_outcome(transfer_id, transfer_version, "unknown", str(exc))
                raise
            with write_transaction(self.conn):
                latest, latest_transfer, latest_context = self._state(task_id)
                if (latest["updated_at"] != task_version or latest_transfer["id"] != transfer_id
                        or latest_transfer["updated_at"] != transfer_version or latest_context != context
                        or latest.get("_recovery_reservation_version") != task.get("_recovery_reservation_version")
                        or not self._can_recheck_manifest(latest, latest_transfer, latest_context)):
                    raise ValueError("核对期间任务、转存或配置已变化，请刷新")
                self._manifest_transfer(latest, latest_transfer)
                checked_at = iso()
                result = {**recorded, "snapshotTruncated": False, "fileRecheck": {
                    "transferVersion": transfer_version, "outputId": output.file_id, "outputSize": output.size,
                    "previousFiles": transfer.get("discovered_files"), "checkedAt": checked_at,
                }}
                self.conn.execute(
                    """UPDATE transfer_job SET discovered_files_json=?, submit_result_json=?, updated_at=? WHERE id=?""",
                    (json.dumps(files, ensure_ascii=False), json.dumps(result, ensure_ascii=False), checked_at, transfer_id),
                )
        finally:
            _manifest_checks.remove(transfer_id)

    def _require_replaceable(self, task: Row, transfer: Row, context: FrozenDeliveryContext, *,
                             confirmed_pack: str | None = None) -> str | None:
        from app.services.episode_identity.execution_files import received_files_exclude_target

        inherited = held_file_review(task) or self._cutover_owner(task["id"])
        if inherited:
            if not held_file_review(task) and (
                task["state"] != "failed" or task.get("failure_stage") != "transfer"
                or task.get("failure_code") not in {"file_identity_unconfirmed", "file_target_conflict"}
                or task.get("completion_policy") != "asset_delivery_v1"
            ):
                raise ValueError("请在原转存任务中核对已接收文件")
            verify_inherited_absence(self.conn, task, transfer)
        if (
            task.get("media_kind") != "tv"
            or not isinstance(context, FrozenDeliveryContextV2)
            or task.get("episode_hold_reason")
            or not subscription_wants_task(self.conn, task["id"])
            or any(task.get(key) for key in (
                "cloud_file_id", "transferred_cloud_file_id", "local_strm_path", "organizer_intent_json", "delivery_intent_id",
                "delivery_receipt_id", "drivemby_gate_json",
            ))
        ):
            raise ValueError("本集已有文件处理或交付记录，或已超出当前订阅范围")
        pack_hash = None
        if confirmed_pack is not None:
            if inherited:
                raise ValueError("历史迁移任务请先核对原转存")
            pack_hash = validate_alternate(self.conn, task, transfer, confirmed_pack)
        elif not inherited and not received_files_exclude_target(self.conn, task, transfer):
            raise ValueError("请先核对整包文件清单和所有视频编号，确认本集缺失后再换源")
        other = self.conn.execute(
            """SELECT 1 FROM pipeline_task
               WHERE tmdb_id=? AND media_kind='tv' AND season=? AND episode=?
                 AND id<>? AND replaces_task_id IS NOT NULL
                 AND state NOT IN ('adopted','cancelled','completed') LIMIT 1""",
            (task["tmdb_id"], task["season"], task["episode"], task["id"]),
        ).fetchone()
        if other:
            raise ValueError("本集已有换源任务，请先核对该任务")
        if replacement_target_present(self.conn, task, context):
            raise ValueError("当前库存已有本集，请先核对现有文件")
        return pack_hash

    def _confirmed_pack_options(
        self, task: Row, transfer: Row, context: FrozenDeliveryContextV2,
    ) -> list[dict[str, str | bool]]:
        from app.services.episode_identity.candidates import proofs_for_target
        from app.services.episode_identity.execution_files import strictly_reusable_pack
        from app.services.episode_identity.confirmed_pack import whole_pack
        from app.services.filesystem_catalog.query import CatalogQuery

        options: list[dict[str, str | bool]] = []
        seen: set[str] = set()
        with CatalogQuery(self.conn).snapshot():
            for proof in proofs_for_target(self.conn, context.episode_identity_id):
                source = proof.claim
                if not whole_pack(self.conn, source):
                    continue
                row = self.conn.execute(
                    """SELECT r.id, r.title FROM resource_origin o JOIN resource_item r ON r.id=o.resource_id
                       WHERE o.id=? AND r.transfer_type='magnet' AND r.permanent_state IS NULL""",
                    (source.origin_id,),
                ).fetchone()
                if row is None or row["id"] in seen:
                    continue
                if len(seen) == 12:
                    break
                seen.add(row["id"])
                try:
                    pack_hash = self._require_replaceable(task, transfer, context, confirmed_pack=row["id"])
                    can_reuse = bool(pack_hash and strictly_reusable_pack(
                        self.conn, task, pack_hash, context.drive_id, context.transfer_target_dir,
                    ))
                except (ValueError, KeyError):
                    continue
                options.append({"resource_id": row["id"], "title": row["title"], "can_reuse": can_reuse})
                if len(options) == 5:
                    break
        return options

    def _can_replace_source(self, task: Row, transfer: Row, context: FrozenDeliveryContext) -> bool:
        from app.services.filesystem_catalog.query import CatalogQuery

        try:
            with CatalogQuery(self.conn).snapshot():
                self._require_replaceable(task, transfer, context)
        except (ValueError, KeyError):
            return False
        return True

    def replace_source(self, task_id: str, *, task_version: str, transfer_version: str,
                       confirmed_pack: str | None = None, reuse_only: bool = False) -> Row:
        from app.services.episode_identity.execution_files import strictly_reusable_pack
        from app.services.episode_identity.store import EpisodeIdentityStore
        if reuse_only and confirmed_pack is None:
            raise ValueError("仅复用时必须选择经核验的合集")
        identities = EpisodeIdentityStore(self.conn)
        with write_transaction(self.conn), identities.write():
            existing = self.conn.execute(
                "SELECT id FROM pipeline_task WHERE replaces_task_id=?", (task_id,),
            ).fetchone()
            if existing is not None:
                child = self.store.get_task(existing["id"])
                pin = pinned_pack(self.conn, child) or {}
                if pin.get("resource") != confirmed_pack or bool(pin.get("reuse")) != reuse_only:
                    raise ValueError("已存在不同的换源任务，请刷新")
                return child
            task = self.store.get_task(task_id)
            held = held_file_review(task)
            inherited = held or self._cutover_owner(task_id)
            pack_hash = None
            if inherited and confirmed_pack is not None:
                raise ValueError("历史迁移任务请先核对原转存")
            if held:
                task, transfer, context = self._held_replacement(task)
            else:
                task, transfer, context = self._state(task_id)
            if task["updated_at"] != task_version or transfer["updated_at"] != transfer_version:
                raise ValueError("任务或转存结果已变化，请刷新后重新核对")
            if held:
                retire_held_task(self.conn, task)
                self.store._add_event_locked(task_id, task["subscription_id"], "transfer", "transferring", "failed",
                    "已核实原转存缺少本集，旧目录交付已停止，保留原文件及凭据")
            else:
                if inherited:
                    self._require_replaceable(task, transfer, context)
                if self.select(task, transfer.get("discovered_files") or [], transfer) is not None:
                    raise ValueError("原转存已有本集匹配文件，请先核对该文件")
                if not inherited:
                    pack_hash = self._require_replaceable(task, transfer, context, confirmed_pack=confirmed_pack)
            reuse = None
            if reuse_only:
                if not pack_hash or not isinstance(context, FrozenDeliveryContextV2):
                    raise ValueError("缺少可核验的合集证据，未排队")
                reuse = strictly_reusable_pack(self.conn, task, pack_hash, context.drive_id, context.transfer_target_dir)
                if reuse is None:
                    raise ValueError("未找到可唯一复用的原文件，未新建转存")
            subscription = self.conn.execute(
                "SELECT * FROM subscription WHERE id=?", (task["subscription_id"],),
            ).fetchone()
            self.store.transition(
                task_id, TaskState.CANCELLED, "transfer", "原转存记录已保留，本集另行换源",
                commit=False,
            )
            replacement, created = self.store.create_task(
                dict(subscription), task["season"], task["episode"], replaces=(task_id, context),
            )
            if not created or not replacement.get("delivery_context_json"):
                raise ValueError("本集换源任务无法创建，请重新核对交付目录")
            if inherited or pack_hash:
                binding = self.conn.execute("""SELECT e.series_id,b.episode_id FROM episode_task_binding b
                    JOIN episode_identity e ON e.id=b.episode_id JOIN episode_task_binding n ON n.episode_id=b.episode_id
                    WHERE b.task_id=? AND n.task_id=? AND (b.output_tmdb_id,b.output_season,b.output_episode)
                    =(n.output_tmdb_id,n.output_season,n.output_episode)""", (task_id, replacement["id"])).fetchone()
                if not binding or replacement.get("delivery_hold_reason"):
                    raise ValueError("剧集映射已变化，请重新核对")
                self.context(replacement)
                kind = "confirmed_pack_replacement" if pack_hash else "inherited_source_replaced"
                identities.record_event(binding["series_id"], kind, {
                    **({"resource": confirmed_pack, "share": pack_hash} if pack_hash else {}),
                    **({"reuse": {"id": reuse[0], "version": reuse[1]}} if reuse else {}),
                    "originalTask": task_id, "transfer": transfer["id"], "transferVersion": transfer_version,
                    "replacement": replacement["id"], "episode": binding["episode_id"],
                })
            return replacement

    def _prior_file_snapshot(self, task_id: str) -> PriorFileProof | None:
        """Propose reuse only from immutable, independently confirmed past acquisition."""
        from app.contracts.episodes import AirState
        from app.services.episode_identity.candidates import candidate_proof
        from app.services.episode_identity.execution_files import _received_manifest
        from app.services.episode_identity.files import (
            capture_original_files, conflicting_file_identity, resolve_original_files,
        )
        from app.services.episode_identity.schedule import episode_air_state
        from app.services.episode_identity.submission import received_submission
        from app.services.filesystem_catalog.query import CatalogQuery

        with CatalogQuery(self.conn).snapshot():
            task = self.store.get_task(task_id)
            lease = parse_iso(task.get("lease_until"))
            if (
                task["state"] != "failed" or task.get("failure_code") != PRIOR_ACQUISITION
                or task.get("delivery_hold_reason") or task.get("episode_hold_reason")
                or task.get("history_hidden_at") or (lease and lease > utcnow())
                or not subscription_wants_task(self.conn, task_id)
            ):
                return None
            context = self.context(task)
            candidate = self.store.selected_candidate(task_id)
            if not isinstance(context, FrozenDeliveryContextV2) or not candidate:
                return None
            proof = candidate_proof(self.conn, task, candidate)
            episode_id = context.episode_identity_id
            if (
                episode_air_state(
                    self.conn, episode_id, context.output_tmdb_id, context.output_season,
                    context.output_episode,
                ) != AirState.DUE
                or replacement_target_present(self.conn, task, context)
            ):
                return None
            # One exact old request, not the newly allocated local placeholder.
            # Multiple results, in-progress owners and uncertain receipts all stop.
            old_rows = self.conn.execute(
                """SELECT t.*,s.task_id AS original_task,s.resource_id AS original_resource,
                          s.request_sha256,owner.state AS original_state
                   FROM episode_transfer_submission s JOIN transfer_job t ON t.id=s.transfer_job_id
                   JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=t.id
                   JOIN pipeline_task owner ON owner.id=s.task_id
                   WHERE s.drive_id=? AND s.source_sha256=? AND s.no_effect_at IS NULL LIMIT 2""",
                (context.drive_id, resource_share_hash(candidate["transfer_url"])),
            ).fetchall()
            if len(old_rows) != 1:
                return None
            old = old_rows[0]
            if (
                old["original_task"] == task_id or old["original_resource"] != candidate["resource_id"]
                or old["drive_id"] != context.drive_id or old["target_dir"] != context.transfer_target_dir
                or old["state"] != "completed" or old["receive_phase"] != "completed"
                or not old["submitted_at"] or old["original_state"] not in {"cancelled", "completed", "failed"}
            ):
                return None
            original_source, _ = received_submission(self.conn, old, old["original_task"])
            current_source = proof.claim
            # Provider provenance stays frozen. Today's proof may pick one
            # unique file from this original single episode or finite pack.
            receipt = json.loads(old["submit_result_json"] or "{}")
            if not isinstance(receipt, dict) or receipt.get("snapshotTruncated") is not False:
                return None
            listed = _received_manifest(old)
            parent_cid = None
            if len(original_source.episodes) > 1:
                # Old shared destination listings were not per-request evidence.
                # A pack is reusable only in its original isolated batch with
                # the exact pre-submission names and sizes still represented.
                binding = self.conn.execute(
                    "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (old["id"],),
                ).fetchone()
                if not binding or not isolated_historical_pack(dict(binding),dict(old),listed):
                    return None
                parent_cid = binding["cid"]
            observations = capture_original_files(listed, physical_root(self.conn, old))
            selected = historical_pack_member(
                original_source, current_source,
                resolve_original_files(self.conn, current_source, observations), episode_id,
            )
            if selected is None:
                return None
            fid = selected.file_id
            files = [item for item in listed if item.get("id") == fid]
            if len(files) != 1 or conflicting_file_identity(self.conn, old["id"], fid, episode_id):
                return None
            if self.conn.execute(
                """SELECT 1 FROM asset_delivery_receipt WHERE drive_id=? AND cloud_file_id=?
                   UNION ALL SELECT 1 FROM pipeline_task WHERE cloud_drive_id=?
                    AND COALESCE(transferred_cloud_file_id,cloud_file_id)=?
                    AND state NOT IN ('completed','cancelled','failed')
                   UNION ALL SELECT 1 FROM cloud_file f JOIN cloud_file_reference r ON r.file_id=f.id
                    WHERE f.drive_id=? AND f.fid=? AND r.active=1
                   UNION ALL SELECT 1 FROM episode_prior_download_reuse
                    WHERE drive_id=? AND file_id=? LIMIT 1""",
                (context.drive_id, fid, context.drive_id, fid, context.drive_id, fid, context.drive_id, fid),
            ).fetchone():
                return None
            selected_file = _proof(files[0])
            if parent_cid and str(PurePosixPath(selected_file["path"]).parent) != physical_root(self.conn, old):
                return None  # No frozen CID for a nested directory.
            return PriorFileProof(
                task["updated_at"], old["id"], old["updated_at"], old["request_sha256"],
                context.drive_id, current_source, proof.dependency_sha256, selected,
                selected_file, parent_cid,
            )

    def _unused_placeholder(self, task_id: str, original: PriorFileProof) -> tuple[str, ...] | None:
        # This only owns the empty local intent created immediately before the
        # duplicate guard rejected submission. No other reservation or task can
        # refer to that intent, and any evidence of provider I/O blocks reuse.
        row = self.conn.execute(
            """SELECT r.id,p.id,r.updated_at,p.updated_at
               FROM pipeline_task task
               JOIN delivery_reservation r ON r.id=task.delivery_reservation_id
               JOIN delivery_reservation_claim c ON c.reservation_id=r.id AND c.task_id=task.id
               JOIN transfer_job p ON p.id=r.transfer_job_id AND task.transfer_job_id=p.id
               JOIN transfer_job_task link ON link.transfer_job_id=p.id AND link.task_id=task.id
               JOIN episode_transfer_submission source ON source.transfer_job_id=?
               JOIN episode_reservation_binding b ON b.reservation_id=r.id
               WHERE task.id=? AND task.updated_at=? AND task.state='failed' AND task.failure_code=?
                 AND task.completion_policy='asset_delivery_v1' AND task.cloud_file_id IS NULL
                 AND task.transferred_cloud_file_id IS NULL AND task.delivery_receipt_id IS NULL
                 AND task.organizer_intent_json IS NULL AND task.lease_until IS NULL
                 AND b.episode_id=json_extract(task.delivery_context_json,'$.episode_identity_id')
                 AND r.owner_task_id=task.id AND r.phase='bound' AND c.state='active'
                 AND r.chosen_source_sha256=source.source_sha256 AND c.source_sha256=source.source_sha256
                 AND r.submit_attempt_count=0 AND r.submission_started_at IS NULL
                 AND r.lease_until IS NULL AND r.lease_owner IS NULL
                 AND p.id!=? AND p.state='pending' AND p.drive_id=? AND r.drive_id=p.drive_id
                 AND p.target_dir=json_extract(task.delivery_context_json,'$.transfer_target_dir')
                 AND r.root_id=json_extract(task.delivery_context_json,'$.root_id')
                 AND r.binding_version=json_extract(task.delivery_context_json,'$.binding_version')
                 AND COALESCE(p.share_hash,p.url_hash)=source.source_sha256
                 AND p.submitted_at IS NULL AND p.provider_receive_id IS NULL
                 AND p.provider_receive_state IS NULL
                 AND p.submit_result_json IS NULL AND p.discovered_files_json IS NULL
                 AND p.provider_file_refs_json IS NULL
                 AND NOT EXISTS(SELECT 1 FROM delivery_transfer_submit_guard g WHERE g.transfer_job_id=p.id)
                 AND NOT EXISTS(SELECT 1 FROM episode_cutover_request x WHERE x.transfer_id=p.id)
                 AND NOT EXISTS(SELECT 1 FROM delivery_reservation_callback x WHERE x.transfer_job_id=p.id)
                 AND NOT EXISTS(SELECT 1 FROM transfer_job_task x WHERE x.transfer_job_id=p.id AND x.task_id!=task.id)
                 AND NOT EXISTS(SELECT 1 FROM delivery_reservation x WHERE x.transfer_job_id=p.id AND x.id!=r.id)
                 AND NOT EXISTS(SELECT 1 FROM delivery_reservation_claim x WHERE x.reservation_id=r.id AND x.task_id!=task.id AND x.state='active')""",
            (original.transfer_id, task_id, original.task_version, PRIOR_ACQUISITION,
             original.transfer_id, original.drive_id),
        ).fetchone()
        return tuple(row) if row is not None else None

    def exact_prior_file_preflight(self, task_id: str) -> Row:
        """Local-only assessment. Never obtain a drive client or issue a legacy reuse token."""
        from app.services.filesystem_catalog.query import CatalogQuery

        def result(candidate: bool, code: str, reason: str) -> Row:
            return dict(localCandidate=candidate, canImport=False, reasonCode=code, reason=reason)

        with CatalogQuery(self.conn).snapshot():
            proposal = self._prior_file_snapshot(task_id)
            if proposal is None:
                return result(False, "no_local_candidate", "没有可唯一匹配本集的原文件记录。")
            if self._unused_placeholder(task_id, proposal) is None:
                return result(True, "placeholder_changed", "当前任务已变化，不能复用历史文件。")
            # A drive configuration ID can be reused across accounts. Only the
            # accepted original attempt can supply evidence of its principal.
            bound = self.conn.execute(
                """SELECT 1 FROM transfer_request_evidence e JOIN transfer_job t
                   ON t.id=e.transfer_id AND t.submitted_at=e.attempt_at AND t.drive_id=e.drive_id
                   AND t.url_hash=e.source_hash AND t.transfer_type=e.kind
                   WHERE t.id=? AND e.drive_id=? AND e.submission='accepted' AND e.reason='response'
                   AND length(trim(e.account_key))>0""",
                (proposal.transfer_id, proposal.drive_id),
            ).fetchone()
            if not bound:
                return result(True, "original_account_unproven", "已匹配历史文件，但无法确认原转存账号。")
            # Do not substitute the transfer-status endpoint, a directory listing,
            # or another credential. This adapter currently lacks an exact file lookup.
            return result(True, "exact_reader_unavailable", "已匹配历史文件，但当前不支持按文件 ID 核验。")

    async def confirm_prior_file(self, task_id: str, operation_id: str, token: str) -> Row:
        from app.application.acquisition import register_files
        from app.services.episode_identity.files import attach_task_file_evidence, record_original_observation

        def replay() -> Row | None:
            seen = self.conn.execute(
                "SELECT * FROM episode_prior_download_reuse WHERE operation_id=? OR task_id=?",
                (operation_id, task_id),
            ).fetchall()
            if not seen:
                return None
            if len(seen) != 1 or (
                seen[0]["task_id"], seen[0]["operation_id"], seen[0]["preview_sha256"]
            ) != (task_id, operation_id, token):
                raise ValueError("该任务或操作已有复用授权，请刷新")
            return self.store.get_task(task_id)

        if (previous := replay()) is not None:
            return previous
        proposal = self._prior_file_snapshot(task_id)
        placeholder = self._unused_placeholder(task_id, proposal) if proposal is not None else None
        if proposal is None or placeholder is None or proposal.token(task_id, placeholder) != token:
            raise ValueError("原文件、编号或任务已变化，请重新核对")
        _, client = self.drive(proposal.drive_id)
        await verify_source(client, proposal.file, parent_cid=proposal.parent_cid)
        with write_transaction(self.conn):
            if (previous := replay()) is not None:
                return previous
            if (
                self._prior_file_snapshot(task_id) != proposal
                or self._unused_placeholder(task_id, proposal) != placeholder
            ):
                raise ValueError("确认期间原文件、编号或任务已变化，请重新核对")
            reservation_id, empty_id, _, _ = placeholder
            old = self.store.get_transfer(proposal.transfer_id)
            f = proposal.file
            recovered_source = dict(f, parent_cid=proposal.parent_cid) if proposal.parent_cid else f
            now = iso()
            observation = record_original_observation(
                self.conn, proposal.claim, (proposal.original_file,), stage="received",
                complete=False, transfer_job_id=proposal.transfer_id,
            )
            self.conn.execute(
                """INSERT INTO episode_prior_download_reuse VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, operation_id, token, empty_id, proposal.transfer_id,
                 proposal.transfer_version, proposal.request_sha256, proposal.drive_id, f["id"],
                 observation, digest(asdict(proposal.claim)), now),
            )
            register_files(self.conn, old, [f])
            current = self.store.get_task(task_id)
            output = output_task_projection(current, self.context(current))
            identity = json.dumps(dict(
                kind="tv", tmdb_id=output["tmdb_id"], season=output["season"], episode=output["episode"],
            ), sort_keys=True)
            held = self.conn.execute(
                """UPDATE cloud_file SET identity_json=?,state='organizing'
                   WHERE drive_id=? AND fid=? AND transfer_id=?
                   AND state='candidate' AND ownership='system' AND path=?
                   AND (identity_json IS NULL OR identity_json=?) RETURNING id""",
                (identity, proposal.drive_id, f["id"], proposal.transfer_id, f["path"], identity),
            ).fetchone()
            if held is None:
                raise ValueError("历史文件已有其他身份或状态，请先核对")
            self.conn.execute(
                "INSERT INTO cloud_file_reference VALUES(?,'task',?,1)", (held["id"], task_id),
            )
            self.conn.execute(
                "UPDATE transfer_job_task SET transfer_job_id=? WHERE transfer_job_id=? AND task_id=?",
                (proposal.transfer_id, empty_id, task_id),
            )
            self.conn.execute(
                """UPDATE delivery_reservation SET transfer_job_id=?,phase='completed',updated_at=?
                   WHERE id=? AND transfer_job_id=?""",
                (proposal.transfer_id, now, reservation_id, empty_id),
            )
            self.conn.execute(
                "UPDATE transfer_job SET state='cancelled',receive_phase='superseded',updated_at=? WHERE id=?",
                (now, empty_id),
            )
            self.conn.execute(
                """INSERT INTO completed_transfer_recovery
                   (task_id,task_version,transfer_id,transfer_version,drive_id,file_id,source_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (task_id, proposal.task_version, proposal.transfer_id, proposal.transfer_version,
                 proposal.drive_id, f["id"], json.dumps(recovered_source, sort_keys=True), now),
            )
            result = self.store.transition(
                task_id, TaskState.PENDING_ORGANIZE, "transfer",
                "已确认复用原下载，等待整理；未重新请求 115",
                dict(transfer_job_id=proposal.transfer_id, cloud_drive_id=proposal.drive_id,
                     cloud_file_id=f["id"], transferred_cloud_file_id=f["id"], cloud_path=f["path"],
                     pickcode=f["pickcode"], attempt_count=0, resume_state=None),
                utcnow(), commit=False,
            )
            attach_task_file_evidence(self.conn, task_id, observation, f["id"])
            return result

    async def _inspect_prior_file(self, task_id: str) -> RecoveryRemoteCheck:
        proposal = self._prior_file_snapshot(task_id)
        if proposal is None:
            return RecoveryRemoteCheck(
                "unmatched", "本地记录不足，未查询 115，也未重新提交或入库。", 0, 0, False,
            )
        placeholder = self._unused_placeholder(task_id, proposal)
        _, client = self.drive(proposal.drive_id)
        file = proposal.file
        await verify_source(client, file, parent_cid=proposal.parent_cid)
        if self._prior_file_snapshot(task_id) != proposal or self._unused_placeholder(task_id, proposal) != placeholder:
            raise ValueError("核对期间文件、任务或编号已变化，请重新核对")
        return RecoveryRemoteCheck(
            "matched", "历史文件及当前集号已核验。此操作未入库，也未向 115 提交。",
            1, 1, False, file["id"], file["name"], True,
            proposal.token(task_id, placeholder) if placeholder is not None else None,
        )

    async def inspect_remote(self, task_id: str) -> RecoveryRemoteCheck:
        """Bounded read only: finding a file cannot settle an uncertain submit."""
        task = self.store.get_task(task_id)
        if task.get("failure_code") == PRIOR_ACQUISITION:
            return await self._inspect_prior_file(task_id)
        if task['state'] != 'failed' or task.get('failure_stage') != 'transfer' or not task.get('transfer_job_id'):
            raise ValueError('当前任务没有可核对的失败转存')
        context = self.context(task)
        transfer = self.store.get_transfer(task['transfer_job_id'])
        if transfer['drive_id'] != context.drive_id or transfer['target_dir'] != context.transfer_target_dir:
            raise ValueError('原转存账号或目标目录与冻结配置不一致')
        _, client = self.drive(context.drive_id)
        root = physical_root(self.conn,transfer)
        queue = deque([root])
        seen: set[str] = set()
        files: list[Row] = []
        examined = 0
        truncated = False
        while queue and len(seen) < 20 and not truncated:
            path = queue.popleft()
            if path in seen:
                continue
            seen.add(path)
            try:
                listed = await client.list(path, strict=True, fresh=True, max_items=20001-examined)
            except FileNotFoundError:
                if path == root:
                    return RecoveryRemoteCheck('not_found', '原转存目录已不存在，需要核对下载记录', 0, len(seen), False)
                raise ValueError('核对期间原目录发生变化，请重新核对') from None
            for item in listed:
                # Directories consume the same enumeration budget as files.
                # Otherwise a bounded provider page could silently omit files
                # while the caller reports a complete result.
                if examined >= 20000:
                    truncated = True
                    break
                examined += 1
                if (not item.path.startswith(root.rstrip('/') + '/')
                        or str(PurePosixPath(item.path)) != item.path or '..' in PurePosixPath(item.path).parts):
                    raise ValueError('云盘返回了不在原转存目录中的文件')
                if item.is_directory:
                    if len(seen) + len(queue) >= 20:
                        truncated = True
                        break
                    queue.append(item.path)
                else:
                    files.append({'id': item.id, 'name': item.name, 'path': item.path,
                                  'size': item.size, 'pickcode': item.pickcode})
        truncated = truncated or bool(queue)
        if (self.store.get_task(task_id)['updated_at'] != task['updated_at']
                or self.store.get_transfer(transfer['id'])['updated_at'] != transfer['updated_at']
                or self.context(self.store.get_task(task_id)) != context):
            raise ValueError('核对期间任务、转存或配置已变化，请重新核对')
        chosen = self.select(task, files, transfer)
        confirmed = transfer['state'] == transfer.get('receive_phase') == 'completed'
        if truncated:
            status, reason = 'incomplete', '目录达到核对上限，结果不完整，不能据此恢复'
        elif not confirmed:
            status, reason = 'unconfirmed', '已核对目录；原远端提交结果仍需核实，不会重新提交转存'
        elif chosen:
            status, reason = 'matched', '已找到匹配文件；恢复时仍会复核具体文件及任务版本'
        else:
            status, reason = 'unmatched', '当前目录没有唯一匹配文件，请核对文件或来源'
        return RecoveryRemoteCheck(status, reason, len(files), len(seen), truncated,
                                   chosen['id'] if chosen else None, chosen['name'] if chosen else None, confirmed)

    async def confirm(self, task_id: str, file_id: str, *, task_version: str | None = None,
                      transfer_version: str | None = None) -> Row:
        existing = self.conn.execute("SELECT * FROM completed_transfer_recovery WHERE task_id=?", (task_id,)).fetchone()
        current = self.store.get_task(task_id)
        if (existing is not None and task_version == existing["task_version"]
                and transfer_version == existing["transfer_version"] and file_id == existing["file_id"]
                and current["state"] in {"pending_organize", "organizing", "pending_strm", "generating_strm",
                                         "pending_delivery", "awaiting_delivery", "completed"}
                and current.get("transfer_job_id") == existing["transfer_id"]
                and not current.get("delivery_hold_reason")):
            return current
        task, transfer, context = self._file_confirmation_state(task_id, file_id=file_id)
        if ((task_version is not None and task_version != task["updated_at"])
                or (transfer_version is not None and transfer_version != transfer["updated_at"])):
            raise ValueError("任务或转存结果已变化，请刷新后重新核对")
        matches = [item for item in transfer.get("discovered_files") or [] if item.get("id") == file_id]
        if len(matches) != 1:
            raise ValueError("这个文件不在本次转存的唯一文件清单里")
        source = _proof(matches[0])
        if not source["path"].startswith(physical_root(self.conn,transfer).rstrip("/") + "/"):
            raise ValueError("原文件不在冻结的转存目录内")
        _, client = self.drive(context.drive_id)
        await verify_source(client, source)
        if self.conn.in_transaction:
            raise RuntimeError("transfer_recovery_requires_idle_connection")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            latest, latest_transfer, latest_context = self._file_confirmation_state(task_id, file_id=file_id)
            if (latest["updated_at"] != task["updated_at"] or latest_transfer["updated_at"] != transfer["updated_at"]
                    or latest_context != context
                    or latest.get("_recovery_reservation_version") != task.get("_recovery_reservation_version")
                    or [item for item in latest_transfer.get("discovered_files") or [] if item.get("id") == file_id] != matches):
                raise ValueError("核对期间任务、转存或配置已变化，请刷新")
            used = self.conn.execute(
                """SELECT id FROM pipeline_task WHERE id<>? AND cloud_drive_id=?
                   AND COALESCE(transferred_cloud_file_id,cloud_file_id)=? LIMIT 1""",
                (task_id, context.drive_id, file_id),
            ).fetchone()
            if used:
                raise ValueError("原文件已关联其他任务，请核对媒体身份")
            try:
                self.conn.execute(
                    """INSERT INTO completed_transfer_recovery
                       (task_id,task_version,transfer_id,transfer_version,drive_id,file_id,source_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (task_id, task["updated_at"], transfer["id"], transfer["updated_at"], context.drive_id,
                     file_id, json.dumps(source, sort_keys=True), iso()),
                )
            except sqlite3.IntegrityError:
                raise ValueError("该任务或原文件已有恢复记录，请重新核对") from None
            if isinstance(context,FrozenDeliveryContextV2):
                from app.services.episode_identity.execution_files import settle_received_files
                from app.services.episode_identity.cutover import confirm_original_source
                confirm_original_source(self.conn, latest, latest_transfer, file_id)
                settle_received_files(self.conn,task_id,checkpoint=lambda:None,selected_file_id=file_id)
                return self.store.get_task(task_id)
            return self.store.transition(
                task_id, TaskState.PENDING_ORGANIZE, "transfer", "已核对原转存文件，继续整理交付",
                {"cloud_drive_id": context.drive_id, "cloud_file_id": file_id,
                 "cloud_path": source["path"], "pickcode": source["pickcode"], "attempt_count": 0},
                utcnow(), commit=False,
            )

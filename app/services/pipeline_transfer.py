"""``pipeline_task`` 转存阶段的实现：从分享/离线链接提交到 115，一路盯到文件
落进临时目录、确认转存成功或失败。``PipelineEngine`` 只留一层转发，真正的状态
判断和 115 交互都在这个模块里。
"""

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Tuple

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
from app.services.pan115 import (
    Pan115AccessCodeError,
    Pan115Client,
    Pan115OfflineRejectedError,
    Pan115ShareInvalidError,
    Pan115ShareNotReceivableError,
    Pan115ShareReceiveRejectedError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import Pan115PermanentError, safe_error_text
from app.services.pansou import PansouSearchError

if TYPE_CHECKING:
    from app.services.pipeline import PipelineEngine


logger = logging.getLogger("pipeline")

TRANSFER_CONFIRMATION_GRACE_SECONDS = 15 * 60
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


class TempSnapshot(NamedTuple):
    """一次临时目录巡查的结果。

    ``truncated`` 是这个类型存在的全部理由：目录展开有上限，走到上限就停，
    而停下来和「这个包里就这些文件」在返回值上原本一模一样。
    """

    files: List[Dict[str, Any]]
    truncated: bool


class TransferStage:
    """承接 ``PipelineEngine`` 的转存阶段：提交、确认、失败重试、临时目录巡查。

    只持有对引擎的引用，不缓存引擎上的任何状态——``store``/``resources``/
    ``config`` 都是实时转读，设置重载会换掉这些属性，缓存就会读到旧的。
    """

    def __init__(self, engine: "PipelineEngine") -> None:
        self.engine = engine

    @property
    def store(self) -> PipelineStore:
        return self.engine.store

    @property
    def resources(self) -> ResourceCatalog:
        return self.engine.resources

    @property
    def config(self) -> Any:
        return self.engine.config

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
        "duplicate_unresolved":
            "115 已提示存在原转存，但未找到记录或文件；请从转存阶段重新提交",
        "share_receive_rejected":
            "115 拒绝了同一分享的转存请求，未判定分享失效；可从转存阶段重新提交",
        "share_unavailable_uncertain":
            "同一分享的转存没有确认成功，未重复请求 115；可从转存阶段重新提交",
        "provider_unconfirmed":
            "115 未确认同一分享的转存结果，未重复请求；可从转存阶段重新提交",
        # 一批任务选中同一个包时，第一集问出的这句拒绝就是整批的答案。十集各问
        # 一遍只会烧掉十次写请求和对应的风控预算，换回十句一模一样的话。
        "share_not_receivable":
            "115 刚拒绝转存同一分享里的文件，未重复请求；重新检索时会优先换源",
    }

    # 上面几种失败都停在「待转存」等人重新提交，只有这一种已经有了结论：
    # 换个来源。让转述它的兄弟任务也停在换源那一步，别停在原地重试。
    SHARED_TRANSFER_RESUME = {
        "share_not_receivable": TaskState.PENDING_SEARCH,
    }

    async def _submit_transfer(self, task: Dict[str, Any]) -> None:
        if not self.engine._require_cloud_path(
            task, "tempDir", "transfer", TaskState.PENDING_TRANSFER
        ):
            return
        candidate = self.store.selected_candidate(task["id"])
        if not candidate:
            self.store.fail(task["id"], "transfer", "candidate_missing", "未选择资源", True, TaskState.PENDING_SEARCH)
            return
        transfer_type = transfer_type_for_url(candidate["transfer_url"])
        health = None if transfer_type in {"ed2k", "magnet"} else self.store.active_link_health(candidate["transfer_url"])
        forced = task.get("forced_candidate_id") == candidate["id"]
        if not forced and transfer_type == "share":
            if health is None:
                try:
                    checked_candidate = {
                        **candidate,
                        "_access_code": resource_access_code(candidate["transfer_url"]),
                    }
                    checks = await self.engine._pansou_check([checked_candidate])
                    health = checks.get(resource_url_hash(candidate["transfer_url"]))
                except PansouSearchError:
                    self._delay_link_recheck(task, "PanSou 链接检测暂时不可用", None)
                    return
            if health and health.get("state") == "bad":
                alternatives = [
                    item for item in self.store.candidates(task["id"], internal=True)
                    if item["id"] != candidate["id"]
                ]
                if alternatives:
                    # 回检索重挑，不是停在待选源：「待转存 → 待选源」这条边
                    # ``TRANSITIONS`` 根本不认，写下去只会在这一刻抛 ``ValueError``，
                    # 把一条本来还有别的源可用的任务卡死在 worker 里。何况排名早
                    # 就排出了第二名——同一件事在「115 拒收这个分享」那条路上也
                    # 是这么处理的（``SHARED_TRANSFER_RESUME``），没有请人再挑一
                    # 次的道理。刚判死的这条已经被排名过滤掉，不会又被选回来。
                    self.store.transition(
                        task["id"], TaskState.PENDING_SEARCH, "link_check",
                        "所选分享链接已失效，另有候选，重新检索换一条",
                        {"selected_candidate_id": None, "forced_candidate_id": None},
                        utcnow(),
                    )
                else:
                    self._schedule_search_after_link_expiry(task, health)
                return
            # PanSou caches link checks by the public share URL and may return
            # a stale `locked` result even when this origin carries a usable
            # access code. The 115 client reads share metadata with that code
            # before it submits a receive request, so let the authoritative
            # read validate this one case instead of delaying for hours.
            access_code = resource_access_code(candidate["transfer_url"])
            locked_with_code = bool(
                health
                and health.get("state") == "locked"
                and access_code
            )
            if (
                health
                and health.get("state") in {"locked", "uncertain", "unsupported"}
                and not locked_with_code
            ):
                self._delay_link_recheck(task, health.get("summary") or "分享链接状态未确定", health.get("expires_at"))
                return
        drive, client = self.engine._default_drive()
        # 季号是系统填出来的，就先读一眼包里的文件名再决定要不要花这 8 GB。
        # 人工强制指定的那条除外——那是人已经替它作过证。
        if (
            not forced
            and transfer_type == "share"
            and self.engine._season_is_guessed_here(task, candidate)
            and not await self.engine._season_reads_right(task, candidate, client)
        ):
            return
        retry_transfer_id = task.get("retry_transfer_id")
        if retry_transfer_id:
            await self._rearm_retry_transfer(task, client, str(retry_transfer_id))
        reuse_completed, reuse_transfer_id = self._completed_transfer_answers(
            task, candidate["transfer_url"], drive["id"],
        )
        transfer = self.store.find_or_create_transfer(
            task["id"], candidate["transfer_url"], drive["id"],
            self.engine._transfer_target_dir(task),
            # A user-authorized retry has already reconciled its saved
            # provider task above.  If that check found nothing, every older
            # unresolved failure is audit history and must not be selected as
            # the replacement receive job.
            reuse_unconfirmed_failure=not bool(retry_transfer_id),
            reuse_completed=reuse_completed,
            reuse_transfer_id=reuse_transfer_id,
        )
        self.store.set_fields(task["id"], retry_transfer_id=None)
        if transfer["state"] == "failed":
            if transfer.get("failure_code") in self.SHARED_TRANSFER_NOTES:
                shared_code = str(transfer["failure_code"])
                self.store.fail(
                    task["id"], "transfer", shared_code,
                    self.SHARED_TRANSFER_NOTES[shared_code],
                    True,
                    self.SHARED_TRANSFER_RESUME.get(
                        shared_code, TaskState.PENDING_TRANSFER,
                    ),
                )
                return
            self._schedule_invalid_share_retry(
                task, "该资源已由同批任务确认不可用，未再次请求 115"
            )
            return
        if transfer["state"] == "pending":
            # The directory is part of the transfer record.  Once a receive
            # request has been created, changing settings must not redirect
            # its confirmation to a different 115 folder.
            target_dir = str(transfer.get("target_dir") or self.config.tempDir or "").strip()
            await client.ensure_dir_id(target_dir)
            baseline = await self._snapshot_temp(client, target_dir)
            now = utcnow()
            transfer = self.store.update_transfer(
                transfer["id"], state="submitting",
                submit_result={
                    "baselineIds": [item["id"] for item in baseline.files],
                    "snapshotTruncated": baseline.truncated,
                },
                submitted_at=iso(now), deadline_at=iso(now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS)), last_checked_at=iso(now),
                receive_phase="submitted", provider_receive_state=None,
                provider_receive_id=None, provider_code=None, provider_progress=None,
                provider_target_cid=None, provider_file_refs=[], provider_next_check_at=None,
                provider_message=None, provider_checked_at=None,
                provider_unconfirmed_checks=0, provider_terminal_at=None,
                receive_not_found_since=None, last_receive_checked_at=None, receive_check_count=0,
            )
            try:
                # 人工挑集的转存只收选中的那几个文件；空表示整个分享收下，
                # 也就是检索流程一直以来的行为。
                result = await client.offload(
                    candidate["transfer_url"],
                    target_dir,
                    file_ids=transfer.get("selected_file_ids") or None,
                )
            except Pan115AccessCodeError as exc:
                if candidate.get("origin_id"):
                    self.resources.mark_origin_access_error(candidate["origin_id"], str(exc))
                self.store.update_transfer(
                    transfer["id"], state="failed", failure_code="access_code_invalid"
                )
                self.store.transition(
                    task["id"], TaskState.PENDING_SEARCH, "transfer",
                    "该来源访问码无效，已禁用此来源并重新检索其他来源",
                    {"selected_candidate_id": None, "forced_candidate_id": None},
                    utcnow() + timedelta(seconds=30),
                )
                return
            except Pan115ShareInvalidError as exc:
                self.store.update_transfer(
                    transfer["id"], state="failed", failure_code=exc.code
                )
                await self._retire_share_if_corroborated(candidate, exc.code, str(exc))
                self._schedule_invalid_share_retry(task, str(exc))
                return
            except Pan115ShareNotReceivableError as exc:
                # 分享能浏览、不能转存。PanSou 和 115 的只读检查都会说它「可用」，
                # 所以没有任何复检能推翻它——只能把这次转存的结论记下来，让下一次
                # 选源先去试别的来源。不判永久失效：115 没这么说过。
                detail = str(exc)
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code="share_not_receivable",
                    receive_phase="failed",
                    provider_code=exc.provider_code,
                    provider_message=detail,
                    provider_terminal_at=iso(),
                )
                self.resources.mark_share_suspected(
                    candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                    "share_not_receivable", detail,
                )
                self.store.fail(
                    task["id"], "transfer", "share_not_receivable",
                    f"{detail}；已把这个来源排到最后，重新检索时优先换源",
                    True, TaskState.PENDING_SEARCH,
                )
                return
            except Pan115ShareReceiveRejectedError as exc:
                detail = (
                    "115 拒绝了转存请求，未判定分享失效；请确认目标目录和 Cookie 后重试"
                    + (f"（错误码 {exc.provider_code}）" if exc.provider_code else "")
                )
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code="share_receive_rejected",
                    receive_phase="failed",
                    provider_code=exc.provider_code,
                    provider_message=detail,
                    provider_terminal_at=iso(),
                )
                if await self._retire_share_if_corroborated(
                    candidate, "share_receive_rejected", detail,
                ):
                    self._schedule_invalid_share_retry(
                        task, f"{detail}；PanSou 复检同样判定失效",
                    )
                    return
                self.store.fail(
                    task["id"], "transfer", "share_receive_rejected", detail,
                    True, TaskState.PENDING_TRANSFER,
                )
                return
            except Pan115OfflineRejectedError as exc:
                # 提交那一步就被拒了，而且 115 给的码含义明确。这条不能写
                # 「可重新提交」：同一条链接再交一次，回答一个字都不会变。
                detail = str(exc)
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code="offline_link_rejected",
                    receive_phase="failed",
                    provider_code=exc.provider_code,
                    provider_message=detail,
                    provider_terminal_at=iso(),
                )
                self.store.fail(
                    task["id"], "transfer", "offline_link_rejected", detail,
                    True, TaskState.PENDING_SEARCH,
                )
                return
            except Pan115ShareUncertainError as exc:
                offline = transfer_type_for_url(candidate.get("transfer_url") or candidate.get("url") or "") in {"ed2k", "magnet"}
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code="offline_unconfirmed" if offline else "share_unavailable_uncertain",
                )
                if not offline:
                    self.resources.mark_share_suspected(
                        candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                        "share_unavailable_uncertain", str(exc),
                    )
                self.store.fail(
                    task["id"], "transfer", "offline_unconfirmed" if offline else "share_unavailable_uncertain",
                    ("115 离线任务未确认，可重新提交；" if offline else
                     "115 未明确确认分享失效，资源已标记为疑似失效，可重新检测或重试；") + f"{exc}",
                    True, TaskState.PENDING_SEARCH,
                )
                return
            except Pan115PermanentError as exc:
                # 115 直接拒了这次请求（4xx）。转存记录必须跟着落地：留在
                # submitting 上的话，之后每一轮确认都在等一个永远不会来的回执，
                # 直到超时才收场。
                detail = safe_error_text(exc)
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code=exc.code,
                    receive_phase="failed",
                    provider_message=detail,
                    provider_terminal_at=iso(),
                )
                self.store.fail(
                    task["id"], "transfer", exc.code, detail,
                    True, TaskState.PENDING_SEARCH,
                )
                return
            # 走到这里说明 115 受理了这次转存请求。这是唯一能证明分享可转存的
            # 证据，之前那次失败留下的怀疑到此为止。
            self.resources.clear_share_suspicion(
                candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                "115 已受理转存请求",
            )
            provider_state = str(result.get("provider_state") or "unknown")
            provider_id = str(result.get("provider_receive_id") or "").strip() or None
            provider_target = str(
                result.get("provider_target_cid") or result.get("target_cid") or ""
            ).strip() or None
            target_cid = str(result.get("target_cid") or "").strip()
            if provider_target and target_cid and provider_target != target_cid:
                detail = "115 返回的目标目录与本次选择不一致"
                self.store.update_transfer(
                    transfer["id"], state="failed", failure_code="provider_target_mismatch",
                    receive_phase="failed",
                    # 115 自己没报错，这里记的是我们的判断。原来和 fields 里的同名键
                    # 撞在一起，一进这个分支就抛 TypeError。
                    **{
                        **self._provider_transfer_fields(result, result.get("target_cid")),
                        "provider_message": detail,
                    },
                )
                self.store.fail(
                    task["id"], "transfer", "provider_target_mismatch", detail,
                    True, TaskState.PENDING_TRANSFER,
                )
                return
            if provider_state == "failed":
                detail = self._provider_failure_detail(result)
                self.store.update_transfer(
                    transfer["id"], state="failed", failure_code="provider_receive_failed",
                    receive_phase="failed", provider_terminal_at=iso(),
                    **self._provider_transfer_fields(result, result.get("target_cid")),
                )
                self.store.fail(
                    task["id"], "transfer", "provider_receive_failed", detail,
                    True, TaskState.PENDING_TRANSFER,
                )
                return
            refs = self._provider_file_refs_to_files(
                result.get("provider_file_refs"), str(transfer.get("target_dir") or self.config.tempDir or "")
            )
            if provider_state == "completed" and not refs:
                # A terminal provider response without a file reference must
                # be checked immediately. It is never a reason to wait 90m.
                phase = "provider_completed"
            elif provider_state == "completed":
                phase = "discovered"
            elif provider_state in {"duplicate", "already_received"} and not provider_id:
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
            transfer = self.store.update_transfer(
                transfer["id"], state="transferring",
                submit_result={
                    "result": result,
                    "baselineIds": [item["id"] for item in baseline.files],
                    "snapshotTruncated": baseline.truncated,
                },
                discovered_files=refs, stable_observations=0,
                receive_phase=phase, deadline_at=iso(provider_deadline),
                provider_unconfirmed_checks=0,
                **self._provider_transfer_fields(result, result.get("target_cid")),
            )
        # A structured season pack is transferred only once.  Sibling episode
        # tasks covered by the same resource join the shared transfer after
        # 115 has accepted it; each still selects its own discovered video
        # file and completes the later organize/STRM/Emby stages independently.
        transfer_action, completion_term = self._transfer_terms(candidate["transfer_url"])
        shared_action = "转存" if completion_term == "转存" else "离线下载"
        self.store.attach_transfer_for_covered_tasks(
            task["id"], candidate["id"], transfer["id"], drive["id"],
            f"已加入整季{shared_action}，"
            f"{completion_term}完成后将自动处理本集",
        )
        self.store.transition(
            task["id"], TaskState.TRANSFERRING, "transfer",
            (
                # Reusing a finished season pack skips the submit block
                # entirely, so nothing was sent to 115 just now.  Every other
                # wording here reports on a request in flight; this one has
                # to say that the answer was already on disk.
                f"已复用整季{shared_action}结果，正在匹配本集文件"
                if transfer["state"] == "completed"
                else (
                        "115 返回已转存过，正在核验原转存"
                        if completion_term == "转存"
                        # An offline link 115 already holds was never transferred
                        # anywhere; the task it already has is what we now watch.
                        else "115 已有相同的离线任务，正在核验原任务"
                    )
                if transfer.get("provider_receive_state") in {"duplicate", "already_received"}
                else "115 已返回完成，正在核验目标目录"
                if transfer.get("receive_phase") == "provider_completed"
                else "115 已接受，正在核验目标目录"
                if transfer.get("provider_receive_state") == "pending"
                else f"{transfer_action}进行中，{completion_term}完成后将继续处理"
            ),
            {"transfer_job_id": transfer["id"], "cloud_drive_id": drive["id"]},
            utcnow(),
        )

    async def _rearm_retry_transfer(
        self, task: Dict[str, Any], client: Pan115Client, transfer_id: str,
    ) -> None:
        """Reuse an old failed receive when 115 still has it in progress.

        This is read-only.  It prevents a manual retry from submitting a
        second copy when the provider accepted the first request but its
        history endpoint lagged behind.
        """
        try:
            transfer = self.store.get_transfer(transfer_id)
        except KeyError:
            return
        if transfer.get("state") not in {"failed", "transferring", "submitting"}:
            return
        old_deadline = parse_iso(transfer.get("deadline_at"))
        if old_deadline and utcnow() >= old_deadline:
            # This is a historical transfer.  Its provider request can no
            # longer be considered an in-flight duplicate, so the caller may
            # safely create one replacement transfer.
            self.store.update_transfer(
                transfer_id, state="cancelled", receive_phase="superseded",
                failure_code="superseded_by_manual_retry",
            )
            return
        result = (transfer.get("submit_result") or {}).get("result") or {}
        if result.get("type") != "share":
            return
        share_code = str(result.get("share_code") or "").strip()
        target_cid = str(result.get("target_cid") or "").strip()
        if not share_code or not target_cid:
            return
        target_dir = str(transfer.get("target_dir") or self.config.tempDir or "").strip()
        if not target_dir:
            return
        status = await client.share_receive_status(
            share_code, target_cid,
            submitted_at=transfer.get("submitted_at"),
            provider_receive_id=result.get("provider_receive_id"),
        )
        files = await self._snapshot_temp(client, target_dir)
        # 基线存在 submit_result 顶层（和 _confirm_transfer 读的是同一处），不在
        # 115 回的 result 里。原来读错一层，基线恒为空，目标目录里原有的文件
        # 全被当成这次新收到的。
        baseline = set((transfer.get("submit_result") or {}).get("baselineIds") or [])
        discovered = [item for item in files.files if item["id"] not in baseline]
        reusable_state = status.get("state")
        if reusable_state == "duplicate" and status.get("providerReceiveId"):
            reusable_state = "pending"
        status_id = status.get("providerReceiveId") or result.get("provider_receive_id")
        if reusable_state == "pending" and not status_id and not discovered:
            reusable_state = "unknown"
        if reusable_state == "completed" and not discovered:
            reusable_state = "unknown"
        if not discovered and reusable_state not in {"pending", "completed"}:
            # No provider task, receive record, or target file was found.  The
            # old row is now historical and must not be selected again by
            # find_or_create_transfer; the caller will create one replacement
            # shared transfer below.  Unknown/network errors are left alone.
            if reusable_state in {"not_found", "unknown", "failed", "duplicate", "already_received"}:
                self.store.update_transfer(
                    transfer_id, state="cancelled", receive_phase="superseded",
                    failure_code="superseded_by_manual_retry",
                )
            return
        now = utcnow()
        self.store.update_transfer(
            transfer_id,
            state="transferring", failure_code=None,
            receive_phase="discovered" if discovered else "waiting_confirmation",
            provider_receive_state=reusable_state,
            provider_receive_id=status_id,
            discovered_files=discovered,
            stable_observations=0,
            deadline_at=iso(now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS)),
            last_checked_at=iso(now),
            last_receive_checked_at=iso(now),
            receive_check_count=int(transfer.get("receive_check_count") or 0) + 1,
        )
        self.store.set_fields(task["id"], transfer_job_id=transfer_id)

    def _delay_link_recheck(self, task: Dict[str, Any], detail: str, expires_at: Optional[str]) -> None:
        run_at = parse_iso(expires_at) or (utcnow() + timedelta(minutes=30))
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        self.store.transition(task["id"], TaskState.PENDING_TRANSFER, "link_check", f"{detail}；将在链接检测缓存过期后重试", next_run_at=run_at)

    def _schedule_search_after_link_expiry(self, task: Dict[str, Any], health: Dict[str, Any]) -> None:
        run_at = parse_iso(health.get("expires_at")) or (utcnow() + timedelta(minutes=30))
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        self.store.transition(task["id"], TaskState.PENDING_SEARCH, "link_check", "分享链接已失效，等待检测缓存过期后重新搜索", {"selected_candidate_id": None, "forced_candidate_id": None}, run_at)

    async def _retire_share_if_corroborated(
        self, candidate: Dict[str, Any], code: str, detail: str,
    ) -> bool:
        """Retire a share for good only when PanSou says what 115 just said.

        115 answers about *this* account's ability to receive the share, so a
        refusal there is as often 风控, a wrong target directory, or a duplicate
        receive as it is a dead link.  One provider is not enough evidence to
        delete a share from every future search.  It leaves the candidate pool
        permanently only when the independent index reports the link dead too;
        anything weaker is recorded as suspected and stays retryable.
        """
        share_hash = (
            candidate.get("share_hash") or resource_share_hash(candidate["url"])
        )
        transfer_url = candidate.get("transfer_url") or candidate["url"]
        health: Dict[str, Any] = {}
        try:
            checks = await self.engine._pansou_check(
                [{
                    **candidate,
                    "_access_code": resource_access_code(transfer_url),
                }],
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

    def _schedule_invalid_share_retry(self, task: Dict[str, Any], detail: str) -> None:
        delay = timedelta(minutes=30)
        self.store.transition(
            task["id"], TaskState.PENDING_SEARCH, "transfer",
            f"分享资源不可用，已排除该链接；30 分钟后重新搜索：{detail}",
            {"selected_candidate_id": None}, utcnow() + delay,
        )

    @staticmethod
    def _confirmation_deadline_fields(
        transfer: Dict[str, Any], now: datetime
    ) -> Dict[str, Any]:
        """Set the confirmation deadline once, never extend it.

        A provider that keeps reporting "pending" must not be able to push the
        deadline forward on every poll; that would make ``transfer_timeout``
        unreachable and keep the task polling 115 indefinitely.
        """
        if str(transfer.get("deadline_at") or "").strip():
            return {}
        return {
            "deadline_at": iso(
                now + timedelta(seconds=TRANSFER_CONFIRMATION_DEADLINE_SECONDS)
            )
        }

    @staticmethod
    def _provider_file_refs_to_files(refs: Any, target_dir: str) -> List[Dict[str, Any]]:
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
            seen.add(file_id)
            files.append({
                "id": file_id,
                "name": name,
                "path": path or (root.rstrip("/") + "/" + name),
                "size": max(0, int(item.get("size") or 0)),
                "pickcode": item.get("pickcode"),
            })
        return files

    def _provider_transfer_fields(
        self, result: Dict[str, Any], target_cid: Optional[str], checked_at: Optional[str] = None,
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
        if not task.get("transfer_job_id"):
            if not self.engine._require_cloud_path(
                task, "tempDir", "transfer", TaskState.TRANSFERRING
            ):
                return
            self.store.fail(
                task["id"], "transfer", "transfer_missing",
                "未找到本次转存记录，请从转存阶段重试",
                True, TaskState.PENDING_TRANSFER,
            )
            return
        transfer = self.store.get_transfer(task["transfer_job_id"])
        target_dir = str(transfer.get("target_dir") or self.config.tempDir or "").strip()
        if not target_dir:
            self.store.fail(
                task["id"], "transfer", "tempDir_not_configured",
                "未选择 115 临时目录，请在系统设置中选择后手动重试",
                True, TaskState.PENDING_TRANSFER,
            )
            return
        drive, client = self.engine._drive(transfer["drive_id"])
        transfer_action, completion_term = self._transfer_terms(transfer.get("url"))
        if transfer["state"] == "failed":
            failure_code = str(transfer.get("failure_code") or "transfer_failed")
            failure_detail = (
                "115 已提示存在原转存，但未找到接收记录或目标文件，可重新提交"
                if failure_code in {"provider_unconfirmed", "duplicate_unresolved"}
                else f"共享{completion_term}任务失败"
            )
            self.store.fail(
                task["id"], "transfer", failure_code,
                failure_detail, True, TaskState.PENDING_TRANSFER,
            )
            return
        if transfer["state"] != "completed":
            last_checked = parse_iso(transfer.get("last_checked_at"))
            phase_before = transfer.get("receive_phase") or "submitted"
            # Only a terminal provider answer earns an immediate re-check.
            # "reconciling" is the phase the unconfirmed branch below sets on
            # itself, so exempting it here made the check budget feed the
            # bypass that spends it: three checks landed inside ten seconds,
            # the ten-minute window never opened, and every sibling episode
            # riding the same season pack failed with it.  115 needs minutes,
            # not seconds, to make a duplicate receive visible.
            # 这道下限按阶段分两档，理由和上面那段是同一件事的两面：文件还
            # 没出现时问的是「115 那边认不认这单」，那需要分钟级才看得出来；
            # 文件出现之后问的只是「大小还变不变」，那是本地目录快照的比对，
            # 30 秒足够，而这几轮直接压在入库总时长上。
            floor = timedelta(seconds=(
                TRANSFER_STABILITY_POLL_SECONDS
                if phase_before == "discovered"
                else TRANSFER_DISCOVERY_POLL_SECONDS
            ))
            if (
                last_checked
                and utcnow() - last_checked < floor
                and phase_before != "provider_completed"
            ):
                self.store.release(task["id"], last_checked + floor)
                return
            deadline = parse_iso(transfer.get("deadline_at"))
            deadline_expired = bool(deadline and utcnow() >= deadline)
            snapshot = await self._snapshot_temp(client, target_dir)
            baseline_ids = set((transfer.get("submit_result") or {}).get("baselineIds") or [])
            discovered = [item for item in snapshot.files if item["id"] not in baseline_ids]
            submit_result = dict(transfer.get("submit_result") or {})
            # 这一轮走完了就把标志抹掉：目录可能刚被整理过，上一轮的截断不该
            # 一直挂在这条转存上。
            submit_result["snapshotTruncated"] = snapshot.truncated
            receive_result = submit_result.get("result") or {}
            provider_id = str(
                transfer.get("provider_receive_id")
                or receive_result.get("provider_receive_id")
                or ""
            ).strip() or None
            provider_refs = transfer.get("provider_file_refs") or receive_result.get("provider_file_refs") or []
            provider_files = self._provider_file_refs_to_files(provider_refs, target_dir)
            if not discovered and provider_files:
                discovered = provider_files
            if not discovered and receive_result.get("type") == "offline" and provider_id:
                offline_status = await client.offline_task_status(provider_id)
                submit_result["offlineStatus"] = offline_status
                offline_state = str(offline_status.get("state") or "unknown")
                offline_refs = offline_status.get("providerFileRefs") or []
                offline_files = self._provider_file_refs_to_files(offline_refs, target_dir)
                if offline_files:
                    discovered = offline_files
                now = utcnow()
                transfer = self.store.update_transfer(
                    transfer["id"], submit_result=submit_result,
                    **self._provider_transfer_fields({
                        "provider_state": offline_state,
                        "provider_receive_id": offline_status.get("providerReceiveId") or provider_id,
                        "provider_progress": offline_status.get("providerProgress"),
                        "provider_target_cid": offline_status.get("providerTargetCid") or receive_result.get("provider_target_cid"),
                        "provider_file_refs": offline_refs,
                        "provider_message": offline_status.get("providerMessage"),
                        "provider_next_check_at": offline_status.get("providerNextCheckAt"),
                        "provider_code": offline_status.get("providerCode") or receive_result.get("provider_code"),
                    }, receive_result.get("target_cid"), iso(now)),
                    last_receive_checked_at=iso(now),
                    receive_check_count=int(transfer.get("receive_check_count") or 0) + 1,
                )
                if offline_state == "failed" and not discovered:
                    self.store.update_transfer(
                        transfer["id"], state="failed", receive_phase="failed",
                        failure_code="offline_provider_failed", provider_terminal_at=iso(now),
                    )
                    self.store.fail(
                        task["id"], "transfer", "offline_provider_failed",
                        f"115 离线任务失败：{offline_status.get('providerMessage') or '任务已失败'}",
                        True, TaskState.PENDING_TRANSFER,
                    )
                    return
                if offline_state == "pending":
                    transfer = self.store.update_transfer(
                        transfer["id"], receive_phase="waiting_confirmation",
                        **self._confirmation_deadline_fields(transfer, now),
                    )
            if not discovered and receive_result.get("type") == "share" and receive_result.get("duplicate"):
                recovered = await self._recover_duplicate_received_files(
                    task, client, transfer, target_dir,
                )
                # The reconciliation writes a rate-limit marker to the
                # transfer row. Reload the row before the receive-history
                # update below so that marker is not overwritten by the
                # older in-memory submit result.
                transfer = self.store.get_transfer(transfer["id"])
                submit_result = dict(transfer.get("submit_result") or {})
                # 重载会把这一轮刚算出来的巡查结果盖掉，标志要补回去。
                submit_result["snapshotTruncated"] = snapshot.truncated
                receive_result = submit_result.get("result") or receive_result
                if recovered:
                    # 这条补救路径自己去 115 找过文件，走的不是目录展开，
                    # 所以它找回来的东西不受层级上限影响。
                    submit_result["snapshotTruncated"] = False
                    discovered = [
                        item for item in recovered if item["id"] not in baseline_ids
                    ]
            # A provider response is authoritative for the receive state.  A
            # history lookup is only a read-only reconciliation step when the
            # submission did not include the files or a usable task id.
            receive_status: Dict[str, Any] = {}
            if not discovered and receive_result.get("type") == "share":
                share_code = str(receive_result.get("share_code") or "").strip()
                target_cid = str(receive_result.get("target_cid") or "").strip()
                if share_code and target_cid:
                    receive_status = await client.share_receive_status(
                        share_code,
                        target_cid,
                        submitted_at=transfer.get("submitted_at"),
                        provider_receive_id=receive_result.get("provider_receive_id"),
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
                    status_id = str(receive_status.get("providerReceiveId") or provider_id or "").strip() or None
                    status_refs = receive_status.get("providerFileRefs") or []
                    status_files = self._provider_file_refs_to_files(status_refs, target_dir)
                    if status_files:
                        discovered = status_files
                    provider_id = status_id
                    status_target = str(receive_status.get("providerTargetCid") or "").strip()
                    if status_target and status_target != target_cid and not discovered:
                        self.store.update_transfer(
                            transfer["id"], state="failed", receive_phase="failed",
                            failure_code="provider_target_mismatch",
                            provider_terminal_at=iso(now),
                        )
                        self.store.fail(
                            task["id"], "transfer", "provider_target_mismatch",
                            "115 接收记录的目标目录与本次转存目录不一致",
                            True, TaskState.PENDING_TRANSFER,
                        )
                        return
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
                        "provider_code": receive_status.get("providerCode") or receive_result.get("provider_code"),
                    }
                    transfer = self.store.update_transfer(
                        transfer["id"], submit_result=submit_result,
                        **self._provider_transfer_fields(status_result, target_cid, iso(now)),
                        receive_not_found_since=not_found_since,
                        last_receive_checked_at=iso(now),
                        receive_check_count=receive_check_count,
                    )
                    if status == "failed" and not discovered:
                        self.store.update_transfer(
                            transfer["id"], state="failed",
                            receive_phase="failed",
                            failure_code="provider_receive_failed",
                            provider_terminal_at=iso(now),
                        )
                        self.store.fail(
                            task["id"], "transfer", "provider_receive_failed",
                            f"115 明确返回失败：{receive_status.get('providerMessage') or '接收记录已失败'}",
                            True, TaskState.PENDING_TRANSFER,
                        )
                        return
                    if status == "completed" and not discovered:
                        self.store.update_transfer(
                            transfer["id"], state="failed", receive_phase="failed",
                            failure_code="provider_completed_no_files",
                            provider_terminal_at=iso(now),
                        )
                        self.store.fail(
                            task["id"], "transfer", "provider_completed_no_files",
                            "115 已返回转存完成，但目标目录没有文件，请检查目标目录后重试",
                            True, TaskState.PENDING_TRANSFER,
                        )
                        return
                    if status in {"pending", "duplicate", "already_received"} and status_id:
                        transfer = self.store.update_transfer(
                            transfer["id"], receive_phase="waiting_confirmation",
                            **self._confirmation_deadline_fields(transfer, now),
                        )
                    elif status in {"duplicate", "already_received", "not_found", "unknown"} and not status_id and not discovered:
                        checks = int(transfer.get("provider_unconfirmed_checks") or 0) + 1
                        transfer = self.store.update_transfer(
                            transfer["id"], receive_phase="reconciling",
                            provider_unconfirmed_checks=checks,
                        )
                        if checks >= TRANSFER_UNCONFIRMED_MAX_CHECKS or deadline_expired:
                            self.store.update_transfer(
                                transfer["id"], state="failed", receive_phase="duplicate_unresolved",
                                # Keep the legacy failure code for API and
                                # history compatibility; receive_phase carries
                                # the precise duplicate-unresolved state.
                                failure_code="provider_unconfirmed",
                                provider_terminal_at=iso(now),
                            )
                            self.store.fail(
                                task["id"], "transfer", "provider_unconfirmed",
                                "115 已提示存在原转存，但未找到接收记录或目标文件，可重新提交",
                                True, TaskState.PENDING_TRANSFER,
                            )
                            return
            # Always take the final directory snapshot before timing out.  A
            # file that arrived at the deadline is still a successful transfer
            # and must be allowed to pass the normal stability check.
            checks_exhausted = (
                int(transfer.get("receive_check_count") or 0) >= TRANSFER_RECEIVE_MAX_CHECKS
            )
            if (deadline_expired or checks_exhausted) and not discovered:
                self.store.update_transfer(
                    transfer["id"], state="failed", receive_phase="timed_out",
                    failure_code="transfer_timeout",
                )
                self.store.fail(
                    task["id"], "transfer", "transfer_timeout",
                    f"115 {completion_term} 90 分钟内未完成，未确认文件进入临时目录",
                    True, TaskState.PENDING_TRANSFER,
                )
                return
            previous = transfer.get("discovered_files") or []
            # The first poll that finds files has no previous sizes to compare
            # against, so completion needs three polls in total: one discovery
            # plus two consecutive matches, the latter two a stability poll
            # apart.
            same_sizes = bool(discovered) and self.engine._file_sizes(discovered) == self.engine._file_sizes(previous)
            stable = int(transfer.get("stable_observations") or 0) + 1 if same_sizes else 0
            phase = transfer.get("receive_phase") or "submitted"
            if discovered and not previous and phase != "discovered":
                self.store.transition(
                    task["id"], TaskState.TRANSFERRING, "transfer",
                    "已发现文件，正在确认文件稳定",
                )
                phase = "discovered"
            if stable >= 2:
                phase = "completed"
            transfer = self.store.update_transfer(
                transfer["id"], discovered_files=discovered, stable_observations=stable,
                last_checked_at=iso(), receive_phase=phase,
                state="completed" if stable >= 2 else "transferring",
                # 带上这一轮的巡查是否走完。对不上文件时，失败原因要说得出
                # 「可能是没读到」还是「包里确实没有」。
                submit_result=submit_result,
            )
            if transfer["state"] != "completed":
                delay = (
                    TRANSFER_STABILITY_POLL_SECONDS if discovered
                    else TRANSFER_DISCOVERY_POLL_SECONDS
                )
                self.store.release(task["id"], utcnow() + timedelta(seconds=delay))
                return

        selected = self.engine._select_discovered_file(
            task, transfer.get("discovered_files") or [], transfer,
        )
        if not selected:
            self._fail_unmatched_transfer(task, transfer, completion_term)
            return
        self.store.transition(
            task["id"], TaskState.PENDING_ORGANIZE, "transfer",
            f"{completion_term}完成，已找到匹配文件",
            {"cloud_file_id": selected["id"], "pickcode": selected.get("pickcode"),
             "cloud_path": selected["path"], "attempt_count": 0},
            utcnow(),
        )

    # 走完一个临时目录最多展开这么多层子目录。每展开一层就是一次 115 读，
    # 调高它是拿风控换深度，所以上限不动——但走没走完必须说出来。
    SNAPSHOT_MAX_DIRECTORIES = 20

    async def _snapshot_temp(
        self, client: Pan115Client, target_dir: Optional[str] = None
    ) -> "TempSnapshot":
        root = str(target_dir or self.config.tempDir or "").strip()
        if not root:
            raise ValueError("未选择 115 临时目录")
        queue = [root]
        files: List[Dict[str, Any]] = []
        expanded = 0
        while queue and expanded < self.SNAPSHOT_MAX_DIRECTORIES:
            path = queue.pop(0)
            expanded += 1
            for item in await client.list(path):
                if item.is_directory:
                    queue.append(item.path)
                else:
                    files.append({
                        "id": item.id, "name": item.name, "path": item.path,
                        "size": int(item.size), "pickcode": item.pickcode,
                    })
        # 队列还剩东西就是没走完。原来这里直接 return，漏掉的文件后面表现为
        # 「未找到匹配文件」，看不出是包里真没有还是根本没读到那一层。
        return TempSnapshot(files, bool(queue))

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
        if marker and (now - marker).total_seconds() < 600:
            return []
        query = str(task.get("title") or "").strip()
        if not query:
            return []
        submit_result["duplicateSearchAt"] = iso(now)
        self.store.update_transfer(transfer["id"], submit_result=submit_result)
        try:
            results = await client.search(query)
        except Exception as exc:
            submit_result["duplicateSearchStatus"] = "error"
            self.store.update_transfer(transfer["id"], submit_result=submit_result)
            logger.warning(
                "duplicate receive reconciliation search failed (%s)",
                type(exc).__name__,
            )
            return []
        submit_result["duplicateSearchStatus"] = "ok"
        submit_result["duplicateSearchResultCount"] = len(results)
        root = target_dir.rstrip("/") or "/"
        normalized_query = normalize_title(query)
        recovered: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for item in results:
            if item.is_directory or Path(item.name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            path = str(item.path or "")
            if root != "/" and not (path == root or path.startswith(root + "/")):
                continue
            if normalized_query and normalized_query not in normalize_title(path):
                continue
            if item.id in seen:
                continue
            seen.add(item.id)
            recovered.append({
                "id": item.id,
                "name": item.name,
                "path": path,
                "size": int(item.size),
                "pickcode": item.pickcode,
            })
        if recovered:
            logger.info("duplicate receive reconciliation found %d files", len(recovered))
        submit_result["duplicateSearchMatchedCount"] = len(recovered)
        self.store.update_transfer(transfer["id"], submit_result=submit_result)
        return recovered

    def _completed_transfer_answers(
        self, task: Dict[str, Any], url: str, drive_id: str,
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
            url, drive_id, self.engine._transfer_target_dir(task),
        )
        if not finished:
            return True, None
        # 一个分享可以被收进来不止一次，最新的那次未必是最全的：人挑着补一集
        # 时收的是窄的一条。只问最新的，整包那次就白收了——任务听到「没有现成
        # 的」，转头又去敲一次 115，收回来的还是别人的文件。
        for transfer in finished:
            if self.engine._select_discovered_file(
                task, transfer.get("discovered_files") or [], transfer,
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
        truncated = bool(
            (transfer.get("submit_result") or {}).get("snapshotTruncated")
        )
        observed = self.engine._observed_wrong_season(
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
        # 出路有两条，都写在失败里：包已经完整收在手里了，重收一次收到的还是同样
        # 几个文件，所以重试走的是换源（见 pipeline_store._RETRY_FROM_SEARCH_CODES），
        # 而人如果看得出包里哪个文件就是这一集，直接指认它。
        self.store.fail(
            task["id"], "transfer", "file_not_matched",
            f"{detail}。可在这一集里指认包中的文件，或重试换个源",
            True, TaskState.PENDING_SEARCH,
        )

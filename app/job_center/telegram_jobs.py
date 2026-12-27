"""TelegramJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from datetime import timedelta
from typing import Callable, TYPE_CHECKING
from app.services.telegram_source import TelegramSourceService
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
import asyncio
from datetime import datetime, timezone
from typing import Any, Dict

from app.pipeline_store import iso, utcnow

from .constants import (
    TELEGRAM_EGRESS_FAILURE_CODES,
    TELEGRAM_SYNC_MAX_ATTEMPTS,
    TELEGRAM_SYNC_MIN_STALL_SECONDS,
    TELEGRAM_SYNC_TIMEOUT_SECONDS,
    _JobDeferred,
    _JobExecutionError,
    _json,
)


from .execution_utils import _run_with_progress_timeout, _as_datetime


@dataclass(frozen=True)
class TelegramJobsDependencies:
    checkpoint: Callable[[str], None]
    classify_collected_resources: Callable[..., dict]
    conn: sqlite3.Connection
    jobs: JobStore
    telegram: TelegramSourceService


class TelegramJobs:
    def __init__(self, dependencies: TelegramJobsDependencies):
        self.dependencies = dependencies

    async def telegram_recent_index(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        since_at = str(metadata.get("sinceAt") or iso(utcnow() - timedelta(days=30)))
        try:
            self.dependencies.telegram.prepare_recent_index(job["id"], since_at, metadata.get("channelId"))
            self.dependencies.checkpoint(job["id"])
            result = await self.dependencies.telegram.process_recent_index_chunk(
                job["id"], cancel_check=lambda: self.dependencies.jobs.cancelled(job["id"]),
            )
        except ValueError as exc:
            if str(exc) == "Telegram 用户账号未登录":
                self.dependencies.jobs.finish(
                    job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后将继续",
                    failure_code="telegram_not_authorized", failure_detail=str(exc),
                )
                raise _JobDeferred() from None
            raise

        for channel in result.get("channels", []):
            self.dependencies.jobs.relate(
                job["id"], "telegram_recent_index", str(channel["id"]), "blocking",
                str(channel.get("title") or "Telegram 频道"),
            )
        if self.dependencies.jobs.cancelled(job["id"]):
            self.dependencies.telegram.cancel_recent_index(job["id"])
            self.dependencies.jobs.finish(job["id"], "cancelled", "Telegram 索引已在安全批次边界停止")
            raise _JobDeferred()
        classified = {"bindings": 0}
        if int(result.get("chunkResourceCount") or 0):
            # This is local classification only.  It refreshes waiting task
            # candidates but never issues PanSou, 115, or player requests.
            classified = self.dependencies.classify_collected_resources()
        processed = int(result.get("processedCount") or 0)
        resources = int(result.get("resourceCount") or 0)
        unique = int(result.get("uniqueResourceCount") or 0)
        if result.get("state") == "failed":
            raise RuntimeError("Telegram 近 30 天索引有频道连续失败")
        if result.get("state") == "cancelled":
            self.dependencies.jobs.finish(job["id"], "cancelled", "Telegram 索引已取消")
            raise _JobDeferred()
        if result.get("state") == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(
                utcnow() + timedelta(seconds=30)
            ))
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "Telegram 索引遇到临时错误，稍后重试",
                failure_code="telegram_temporary_error", next_run_at=next_run_at,
            )
            raise _JobDeferred()
        if result.get("state") == "completed":
            self.dependencies.jobs.progress(
                job["id"], "classify",
                f"近 30 天索引完成：{processed} 条消息，{resources} 个链接，新增 {unique} 个资源"
                + (f"，已关联 {classified['bindings']} 个订阅资源" if classified.get("bindings") else ""),
                processed, processed, indeterminate=False,
            )
            return

        # A channel row nothing can claim keeps its stale next_run_at forever,
        # and handing that past timestamp to defer makes the job instantly
        # re-leasable: it spun roughly 370 times a second and starved the
        # pipeline worker.  The next batch never gets scheduled into the past.
        floor = utcnow() + timedelta(seconds=2)
        next_runs = [
            parsed
            for parsed in (
                _as_datetime(channel.get("nextRunAt"))
                for channel in result.get("channels", [])
            )
            if parsed is not None
        ]
        next_run_at = iso(max(min(next_runs), floor) if next_runs else floor)
        self.dependencies.jobs.progress(
            job["id"], "index",
            f"已处理 {processed} 条消息，收集 {resources} 个 115 链接，新增 {unique} 个资源",
            processed, None, indeterminate=True,
        )
        self.dependencies.jobs.defer(
            job["id"], "index", "已安全处理一批消息，排队继续读取",
            next_run_at,
        )
        raise _JobDeferred()

    async def telegram_access_code_backfill(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        keys = ("processed", "recovered", "noCode", "unavailable", "failed")
        base = {key: int(metadata.get(key) or 0) for key in keys}

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({
                "cursor": next_cursor,
                **{key: base[key] + int(stats.get(key) or 0) for key in keys},
            })
            self.dependencies.jobs.update_metadata(job["id"], metadata)
            self.dependencies.jobs.progress(
                job["id"], "read", "正在回读 Telegram 原消息",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.dependencies.telegram.process_access_code_backfill(
            items, cursor, checkpoint,
            cancel_check=lambda: self.dependencies.jobs.cancelled(job["id"]),
        )
        metadata.update({
            "cursor": int(result.get("cursor") or cursor),
            **{key: base[key] + int(result.get(key) or 0) for key in keys},
        })
        self.dependencies.jobs.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.dependencies.jobs.cancelled(job["id"]):
            self.dependencies.jobs.finish(job["id"], "cancelled", "访问码回补已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.dependencies.jobs.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5)))
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续回补",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=next_run_at,
            )
            raise _JobDeferred()
        self.dependencies.jobs.progress(
            job["id"], "complete",
            f"访问码回补完成：恢复 {metadata['recovered']} 个，"
            f"原消息无访问码 {metadata['noCode']} 个，不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def telegram_access_code_reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        keys = ("processed", "corrected", "cleared", "review", "unavailable", "failed")
        base = {key: int(metadata.get(key) or 0) for key in keys}

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({
                "cursor": next_cursor,
                **{key: base[key] + int(stats.get(key) or 0) for key in keys},
            })
            self.dependencies.jobs.update_metadata(job["id"], metadata)
            self.dependencies.jobs.progress(
                job["id"], "read", "正在复核 Telegram 多网盘访问码",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.dependencies.telegram.process_access_code_reconcile(
            items, cursor, checkpoint,
            cancel_check=lambda: self.dependencies.jobs.cancelled(job["id"]),
        )
        for key in keys:
            metadata[key] = base[key] + int(result.get(key) or 0)
        metadata["cursor"] = int(result.get("cursor") or cursor)
        self.dependencies.jobs.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.dependencies.jobs.cancelled(job["id"]):
            self.dependencies.jobs.finish(job["id"], "cancelled", "访问码复核已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.dependencies.jobs.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续复核",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5))),
            )
            raise _JobDeferred()
        self.dependencies.jobs.progress(
            job["id"], "complete",
            f"访问码复核完成：修正 {metadata['corrected']} 个，"
            f"清除串码 {metadata['cleared']} 个，待确认 {metadata['review']} 个，"
            f"原消息不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def telegram_sync(self, job: Dict[str, Any]) -> None:
        result = self.dependencies.telegram.enqueue_sync(job["target_id"], job["mode"])
        child = result["id"]
        self.dependencies.jobs.relate(
            job["id"], "telegram_sync", child, "blocking", job["title"]
        )
        while True:
            self.dependencies.checkpoint(job["id"])
            row = self.dependencies.conn.execute(
                "SELECT * FROM telegram_sync_job WHERE id = ?", (child,)
            ).fetchone()
            if not row:
                raise RuntimeError("Telegram 同步记录不存在")
            if row["state"] == "completed":
                event = self.dependencies.conn.execute(
                    """SELECT message_count, resource_count FROM telegram_sync_event
                       WHERE channel_id = ? AND kind = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (row["channel_id"], row["mode"]),
                ).fetchone()
                processed = int(event["message_count"]) if event else 0
                collected = int(event["resource_count"] or 0) if event else 0
                classified = {"bindings": 0}
                # 一条新分享都没收到就没有东西可分类。分类是一整段同步代码
                # （``def`` 不是 ``async def``），一次约 0.5 秒全程按住事件
                # 循环——生产上近 7 天 2629 次增量同步里只有 100 次真收到了
                # 新资源，剩下 97% 是拿半秒的停顿换一个零。上面
                # ``_telegram_recent_index`` 一直是这么守的，这里补齐。
                if collected:
                    classifier = self.dependencies.classify_collected_resources
                    if callable(classifier):
                        classified = classifier()
                self.dependencies.jobs.progress(
                    job["id"], "index",
                    "频道消息索引完成" + (
                        f"，已关联 {classified['bindings']} 个资源"
                        if classified["bindings"] else ""
                    ),
                    processed, processed,
                    indeterminate=False,
                )
                return
            if row["state"] == "pending" and row["next_run_at"]:
                try:
                    next_run = datetime.fromisoformat(row["next_run_at"])
                    if next_run.tzinfo is None:
                        next_run = next_run.replace(tzinfo=timezone.utc)
                    if next_run > utcnow():
                        self.guard_telegram_attempts(child, dict(row))
                        self.dependencies.jobs.defer(
                            job["id"], "sync",
                            "Telegram 连接暂时失败，稍后自动重试",
                            row["next_run_at"],
                        )
                        raise _JobDeferred()
                except ValueError:
                    pass
            if row["state"] == "failed":
                code = str(row["failure_code"] or "telegram_sync_failed")
                message = {
                    "session_invalid": "Telegram 登录已失效，请重新登录",
                    "channel_inaccessible": "Telegram 频道不可访问，请检查频道权限",
                }.get(code, "Telegram 频道同步失败，已记录具体错误状态")
                raise _JobExecutionError(code, message)
            self.dependencies.jobs.progress(
                job["id"], "sync", "正在串行处理频道消息",
                0, None, indeterminate=True,
            )

            def report_sync_progress(count: int) -> None:
                self.dependencies.jobs.progress(
                    job["id"], "sync", f"已处理 {count} 条频道消息",
                    count, None, indeterminate=True,
                )

            try:
                await _run_with_progress_timeout(
                    lambda report: self.dependencies.telegram.process_one_sync(
                        progress=report,
                        cancel_check=lambda: self.dependencies.jobs.cancelled(job["id"]),
                        job_id=child,
                    ),
                    report_sync_progress,
                    TELEGRAM_SYNC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                requeue = getattr(self.dependencies.telegram, "requeue_sync_job", None)
                if callable(requeue):
                    requeue(
                        child,
                        iso(utcnow() + timedelta(seconds=30)),
                        "telegram_sync_timeout",
                    )
                current = self.dependencies.conn.execute(
                    "SELECT * FROM telegram_sync_job WHERE id = ?", (child,)
                ).fetchone()
                if current:
                    self.guard_telegram_attempts(child, dict(current))
                self.dependencies.jobs.defer(
                    job["id"], "sync",
                    "Telegram 同步暂时无响应，已释放队列，稍后继续",
                    iso(utcnow() + timedelta(seconds=30)),
                )
                raise _JobDeferred() from exc
            await asyncio.sleep(0.2)

    def guard_telegram_attempts(self, child: str, row: Dict[str, Any]) -> None:
        """Fail a channel whose sync has been failing for a whole backoff cycle.

        Retrying forever is the wrong answer to a broken egress: the job stays
        in the queue looking like it is merely waiting its turn, and nothing
        ever tells anyone the resource index stopped moving hours ago.

        Both the count and the clock have to agree.  A timing-out sync is
        requeued thirty seconds later, so counting alone would spend the whole
        budget inside a quarter hour and turn a proxy restart into manual work.
        """
        attempts = int(row.get("attempt_count") or 0)
        if attempts < TELEGRAM_SYNC_MAX_ATTEMPTS:
            return
        if self.stalled_seconds(row) < TELEGRAM_SYNC_MIN_STALL_SECONDS:
            return
        code = str(row.get("failure_code") or "") or "telegram_unreachable"
        abandon = getattr(self.dependencies.telegram, "abandon_sync_job", None)
        if callable(abandon):
            abandon(child, code)
        if code in TELEGRAM_EGRESS_FAILURE_CODES:
            raise _JobExecutionError(
                "telegram_unreachable",
                f"连续 {attempts} 次未能连上 Telegram（{code}），已停止重试。"
                "请检查代理到 Telegram 的出口是否可用；出口恢复后会自动重新排期。",
            )
        raise _JobExecutionError(
            "telegram_sync_failed",
            f"连续 {attempts} 次同步都出错（{code}），已停止重试。"
            "连得上 Telegram，是同步过程本身失败了——错误码里的类型名就是抛出的"
            "异常，去运行日志里查它；修好之后会自动重新排期。",
        )

    @staticmethod
    def stalled_seconds(row: Dict[str, Any]) -> float:
        """How long this sync has been failing, measured from when it started."""
        started = str(row.get("created_at") or "")
        if not started:
            return 0.0
        try:
            since = datetime.fromisoformat(started)
        except ValueError:
            return 0.0
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return (utcnow() - since).total_seconds()

    async def index_clear(self, job: Dict[str, Any]) -> None:
        self.dependencies.checkpoint(job["id"])
        self.dependencies.jobs.progress(job["id"], "clear", "清理本地频道索引", 0, 1)
        self.dependencies.telegram.clear_index(
            None if job["target_id"] == "all" else job["target_id"]
        )
        self.dependencies.jobs.progress(job["id"], "clear", "频道索引清理完成", 1, 1)

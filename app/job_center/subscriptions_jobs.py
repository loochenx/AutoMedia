"""SubscriptionJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from datetime import timedelta
from typing import Callable, Awaitable, TYPE_CHECKING
from app.application.pipeline_delivery_context import DeliveryContextError
from app.services.episode_identity.rematch import rematch_task
from app.db import SubscriptionRepo
from app.pipeline_store import PipelineStore
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog
from app.services.library_inventory import InventoryUnavailable, LibraryInventory
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
import asyncio
from typing import Any, Dict
import httpx

from app.pipeline_store import iso, utcnow
from app.services.pan115_guard import failure_code_for

from .constants import (
    _JobDeferred,
    _json,
)


@dataclass(frozen=True)
class SubscriptionJobsDependencies:
    checkpoint: Callable[[str], None]
    conn: sqlite3.Connection
    enqueue_prewarm: Callable[..., dict]
    enqueue_series_status: Callable[..., dict]
    jobs: JobStore
    inventory: LibraryInventory
    prewarm_allowed: Callable[[str], bool]
    prewarm_subscription: Callable[..., int]
    process_resource_fetch: Callable[[], Awaitable[None]]
    reconcile_subscription: Callable[..., Awaitable[dict]]
    record_resource_refresh: Callable[..., None]
    resources: ResourceCatalog
    subscriptions: SubscriptionRepo
    task_store: PipelineStore
    task_title: Callable[[dict], str]


class SubscriptionJobs:
    def __init__(self, dependencies: SubscriptionJobsDependencies):
        self.dependencies = dependencies


    def rematch_episode(self, job: dict) -> None:
        deps = self.dependencies
        deps.checkpoint(job["id"])
        if job["target_type"] != "pipeline_task":
            raise ValueError("identity_rematch_target_invalid")
        try:
            with write_transaction(deps.conn):
                detail, task = rematch_task(deps.conn, job["target_id"], deps.task_store)
                if task:
                    deps.jobs.relate(job["id"], "pipeline_task", task["id"], "related", deps.task_title(task))
                deps.jobs.finish(job["id"], "succeeded", detail)
        except (InventoryUnavailable, DeliveryContextError) as exc:
            if exc.code == "identity_rematch_execution_evidence":
                deps.jobs.finish(job["id"], "waiting_user", "原任务已有执行记录，请人工核对", failure_code=exc.code)
                return
            # Keep the same durable job while metadata, an active task, or the library catches up.
            delay = min(3600, 60 * 2 ** min(6, max(0, job["attempt_count"] - 1)))
            detail = {
                "episode_output_not_ready": "等待确认当前剧集编号",
                "identity_rematch_air_date_pending": "等待确认本集已播出",
                "identity_inventory_unverified": "等待确认库存文件的剧集编号",
                "identity_rematch_quality_unverified": "等待确认库存文件符合订阅画质要求",
                "identity_rematch_active_task": "等待同一集的现有任务处理完成",
            }.get(exc.code, str(exc) if isinstance(exc, InventoryUnavailable) else "等待交付条件就绪")
            deps.jobs.finish(job["id"], "waiting_retry", detail, failure_code=exc.code,
                             next_run_at=iso(utcnow() + timedelta(seconds=delay)))

    async def reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        mode = job.get("mode") or ""
        continuing_seasons = "seasonRetryAttempts" in metadata
        season_attempts = int(metadata.get("seasonRetryAttempts", 0))
        completed = set(metadata.get("completedSubscriptionIds", []))
        subscriptions = [
            item for item in self.dependencies.subscriptions.fetch_all()
            if item.get("enabled")
            and (job["target_id"] == "all" or item["id"] == job["target_id"])
            and item["id"] not in completed
            and (not mode.startswith("scope:") or mode == f"scope:{item.get('reconcile_token')}"
                 or (continuing_seasons and not item.get("reconcile_token")))
        ]
        total = len(subscriptions)
        self.dependencies.jobs.progress(
            job["id"], "reconcile", "开始计算缺失内容", 0, total,
            indeterminate=False,
        )
        errors: list[Exception] = []
        inventory_wait: InventoryUnavailable | None = None
        for index, subscription in enumerate(subscriptions, 1):
            self.dependencies.checkpoint(job["id"])
            try:
                if metadata.get("classifyResources") and not continuing_seasons:
                    self.dependencies.resources.classify_subscription_work(subscription)
                result = await self.reconcile_subscription(job, subscription, force=mode == "refresh" and not continuing_seasons)
            except InventoryUnavailable as exc:
                inventory_wait = exc
                if job["target_id"] != "all" or exc.code != "identity_inventory_backfill_pending":
                    break
                continue
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                if job["target_id"] != "all":
                    raise
                errors.append(exc)
                self.dependencies.jobs.progress(
                    job["id"], "reconcile", f"{subscription['title']} 核对失败",
                    index, total,
                )
                continue
            initial = metadata.get("prewarmAfterReconcile") and not continuing_seasons
            discovered = result.get("created") and job.get("source") == "scheduled"
            reason = "subscription_initial" if initial else "inventory_new_missing"
            if (not result.get("scopeChanged") and (initial or discovered)
                    and self.dependencies.prewarm_allowed(reason)):
                prewarm = self.dependencies.enqueue_prewarm(
                    subscription["id"], "subscription", reason, force=False,
                )
                self.dependencies.jobs.relate(
                    job["id"], "job_run", prewarm["jobId"], "related",
                    "订阅创建后的条件资源预热" if initial else "新缺集资源预热",
                )
            retry_at = result.get("seasonRetryAt")
            note = "已核对"
            if result.get("scopeChanged"):
                note = "订阅范围已更新"
            elif result.get("settled"):
                note = "已完结收齐"
            elif retry_at:
                note = "已补查可用排期，部分季度稍后重试"
            self.dependencies.jobs.progress(
                job["id"], "reconcile",
                f"{subscription['title']} {note}", index, total,
            )
            if retry_at and job["target_id"] != "all":
                self.dependencies.checkpoint(job["id"])
                if season_attempts >= 2:
                    self.dependencies.jobs.finish(
                        job["id"], "failed", "部分季度排期未核对", failure_code="tmdb_season_unavailable",
                    )
                else:
                    self.dependencies.jobs.update_metadata(job["id"], {**metadata, "seasonRetryAttempts": season_attempts + 1})
                    self.dependencies.jobs.finish(
                        job["id"], "waiting_retry", "等待重试部分季度排期",
                        failure_code="tmdb_season_unavailable", next_run_at=retry_at,
                    )
                return
            if job["target_id"] == "all" and not retry_at:
                completed.add(subscription["id"])
                metadata["completedSubscriptionIds"] = sorted(completed)
                self.dependencies.jobs.update_metadata(job["id"], metadata)
        if inventory_wait is not None:
            self.dependencies.checkpoint(job["id"])
            attempts = int(metadata.get("inventoryRetryAttempts", 0))
            delay = min(600, 30 * 2 ** min(5, attempts))
            self.dependencies.jobs.update_metadata(job["id"], {**metadata, "inventoryRetryAttempts": attempts + 1})
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "等待库存恢复后继续缺集核对",
                stage="inventory", failure_code=inventory_wait.code, failure_detail=str(inventory_wait),
                next_run_at=iso(utcnow() + timedelta(seconds=delay)),
            )
        elif errors:
            raise next((exc for exc in errors if failure_code_for(exc) in {"provider_timeout", "provider_unreachable"}), errors[0])

    async def restart_subscription(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.dependencies.subscriptions.fetch_all()
                if item["id"] == job["target_id"] and item.get("enabled")
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在或已暂停")
        self.dependencies.inventory.require_current()
        # A pipeline task may be in the middle of a 115/STRM safe section.
        # Do not clear rows beneath it; the restart will resume shortly after
        # the worker releases its lease.
        if self.dependencies.task_store.has_unsafe_activity(subscription["id"]):
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "等待当前媒体任务到达安全边界",
                failure_code="subscription_reset_busy",
                next_run_at=iso(utcnow() + timedelta(seconds=10)),
            )
            raise _JobDeferred()

        self.dependencies.jobs.progress(job["id"], "reset", "清除当前订阅的历史记录", 1, 4)
        pipeline_history = self.dependencies.task_store.clear_subscription_history(subscription["id"])
        job_history = self.dependencies.jobs.clear_subscription_history(
            subscription["id"], keep_job_id=job["id"],
            pipeline_task_ids=pipeline_history["taskIds"],
        )
        self.dependencies.jobs.progress(
            job["id"], "reset",
            f"已清除 {pipeline_history['tasks']} 个任务、{pipeline_history['candidates']} 个候选和 {job_history['jobs']} 条作业记录"
            + (f"；另隐藏 {pipeline_history['retainedTasks']} 个任务，交付凭据已保留" if pipeline_history.get('retainedTasks') else ""),
            1, 4,
        )
        self.dependencies.checkpoint(job["id"])
        self.dependencies.inventory.require_current()
        self.dependencies.jobs.progress(job["id"], "inventory", "本地库存已核验", 2, 4)
        self.dependencies.checkpoint(job["id"])
        self.dependencies.jobs.progress(job["id"], "reconcile", "核对订阅缺失内容", 3, 4)
        # 重新开始是用户亲手按的：哪怕这部剧已经完结收齐，也要整套重来一遍。
        try:
            await self.reconcile_subscription(job, subscription, force=True)
        except InventoryUnavailable as exc:
            if exc.code != "identity_inventory_backfill_pending" or int(job["attempt_count"]) >= 5:
                raise
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "等待当前库存编号核对完成",
                failure_code=exc.code, next_run_at=iso(utcnow() + timedelta(seconds=30 * int(job["attempt_count"]))),
            )
            raise _JobDeferred from None
        self.dependencies.checkpoint(job["id"])
        self.dependencies.jobs.progress(job["id"], "prewarm", "强制刷新 PanSou 资源", 4, 4)
        await self.run_prewarm(
            job, subscription, force=True, reason="manual_restart",
        )

    async def reconcile_subscription(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> dict:
        # Record the actual tasks returned by reconciliation, irrespective of existing history.
        result = await self.dependencies.reconcile_subscription(subscription, force=force)
        for task in result.get("createdTasks", []):
            self.dependencies.jobs.relate(
                job["id"], "pipeline_task", task["id"], "related",
                self.dependencies.task_title(task),
            )
        return result

    async def prewarm(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.dependencies.subscriptions.fetch_all()
                if item["id"] == job["target_id"]
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在")
        metadata = _json(job["metadata_json"])
        await self.run_prewarm(
            job, subscription, force=bool(metadata.get("force", True)),
            reason=str(metadata.get("reason") or "manual"),
        )

    async def run_prewarm(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool,
        reason: str,
    ) -> None:
        self.dependencies.jobs.progress(
            job["id"], "schedule", "生成标题和季度查询", 0, None,
            indeterminate=True,
        )
        # Resume the exact children after restart, even for a forced refresh.
        # A retry of a failed search needs a new plan.
        prior = self.dependencies.conn.execute(
            """SELECT f.id,f.error_code FROM job_relation r JOIN resource_fetch_job f ON f.id=r.item_id
               WHERE r.job_id=? AND r.item_type='resource_fetch' AND r.relation_type='blocking'""",
            (job["id"],),
        ).fetchall()
        children = [row["id"] for row in prior] if not any(row["error_code"] for row in prior) else []
        if not children:
            with write_transaction(self.dependencies.conn):
                self.dependencies.prewarm_subscription(
                    subscription, priority=20, reason=reason, force=force, fetch_ids=children,
                )
                for child in children:
                    self.dependencies.jobs.relate(
                        job["id"], "resource_fetch", child, "blocking", "PanSou 查询"
                    )
        total = len(children)
        if not total:
            self.dependencies.record_resource_refresh(
                subscription["id"], result="cached" if not force else "manual_cached",
                skip_reason=None, job_id=job["id"], evaluated=True, started=True,
                completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
            self.dependencies.jobs.progress(
                job["id"], "cache",
                "资源库已有可用资源或查询已命中本地缓存" if not force else "资源查询已命中本地缓存",
                1, 1,
                indeterminate=False,
            )
            return
        self.dependencies.record_resource_refresh(
            subscription["id"], result="running", job_id=job["id"],
            evaluated=True, started=True,
        )
        while True:
            self.dependencies.checkpoint(job["id"])
            rows = self.dependencies.conn.execute(
                f"""SELECT id, state, error_code FROM resource_fetch_job
                    WHERE id IN ({','.join('?' for _ in children)})""",
                children,
            ).fetchall()
            if len(rows) != total:
                raise RuntimeError("资源查询子记录不存在")
            completed = sum(row["state"] == "completed" for row in rows)
            self.dependencies.jobs.progress(
                job["id"], "fetch", f"已完成 {completed}/{total} 个资源查询",
                completed, total, indeterminate=False,
            )
            if completed >= total:
                failures = [row for row in rows if row["error_code"]]
                if failures:
                    self.dependencies.record_resource_refresh(
                        subscription["id"], result="failed", job_id=job["id"],
                        error_code="pansou_unavailable", completed=True,
                    )
                    raise RuntimeError(
                        f"{len(failures)} 个资源查询失败或受到限流"
                    )
                self.dependencies.record_resource_refresh(
                    subscription["id"], result="queried", job_id=job["id"],
                    completed=True, clear_error=True,
                    next_eligible_at=utcnow() + timedelta(hours=12),
                )
                return
            await self.dependencies.process_resource_fetch()
            await asyncio.sleep(0.2)

"""ResourceJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from datetime import timedelta
from typing import Callable, Awaitable, TYPE_CHECKING
from app.config import AppConfig
from app.db import SubscriptionRepo
from app.resource_catalog import ResourceCatalog
from app.services.pan115 import Pan115Client
from app.services.season_alias import SeasonAliasStore
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.pipeline_store import iso, utcnow
from app.services.pan115 import (
    Pan115AccessCodeError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
)
from app.services.pansou import PansouSearchError
from app.services.share_pick import SHARE_WALK_NOTES, names_work

from .constants import (
    _JobDeferred,
    _JobExecutionError,
    _json,
)
from .resource_link_jobs import ResourceLinkCheckJob


@dataclass(frozen=True)
class ResourceJobsDependencies:
    aliases: SeasonAliasStore
    checkpoint: Callable[[str], None]
    config: AppConfig
    conn: sqlite3.Connection
    default_drive: Callable[[], tuple[dict, Pan115Client]]
    jobs: JobStore
    manual_pack_gaps: Callable[[str], list[dict]]
    pansou_check: Callable[..., Awaitable[dict]]
    process_resource_fetch: Callable[[], Awaitable[None]]
    resource_prewarm_queries: Callable[..., list[dict]]
    resource_refresh_candidates: Callable[..., list[dict]]
    resources: ResourceCatalog
    record_refresh: Callable[..., None]
    subscriptions: SubscriptionRepo
    titles: Callable[[dict], list[str]]
    drive: Callable[[str],tuple[dict,Pan115Client]]


class ResourceJobs:
    def __init__(self, dependencies: ResourceJobsDependencies):
        self.dependencies = dependencies

    async def pansou_search(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        if job.get("target_type")=="upgrade_run":
            from app.application.upgrade_acquisition import valid
            try:
                valid(self.dependencies.conn,job["target_id"],self.dependencies.config)
            except ValueError:
                self.dependencies.jobs.progress(job["id"],"skipped","规则或库存已变化",1,1)
                return
        result = self.dependencies.resources.schedule_fetch(
            "pansou",
            str(metadata.get("query") or ""),
            str(metadata.get("mediaKind") or "tv"),
            int(metadata.get("season") or 0),
            priority=int(job.get("priority") or 50),
            reason="upgrade" if job.get("target_type")=="upgrade_run" else "task_missing",
            task_id=metadata.get("taskId"),
        )
        child = result.get("jobId")
        if not child:
            self.dependencies.jobs.progress(
                job["id"], "cache", "资源查询已命中缓存", 1, 1
            )
            return
        self.dependencies.jobs.relate(
            job["id"], "resource_fetch", child, "blocking", job["title"]
        )
        while True:
            self.dependencies.checkpoint(job["id"])
            row = self.dependencies.conn.execute(
                "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                (child,),
            ).fetchone()
            if not row:
                raise RuntimeError("资源查询子记录不存在")
            if row["state"] == "completed":
                if row["error_code"]:
                    raise RuntimeError("PanSou 查询失败或受到限流")
                self.dependencies.jobs.progress(
                    job["id"], "fetch", "PanSou 查询完成", 1, 1
                )
                return
            await self.dependencies.process_resource_fetch()
            await asyncio.sleep(0.2)

    async def resource_refresh(self, job: Dict[str, Any]) -> None:
        """Run one conservative, serial PanSou refresh sweep.

        Selection and matching remain local.  A query is created immediately
        before it is processed so a 429 or outage can stop the sweep without
        leaving a large pending provider queue behind.
        """

        if job.get("source") != "manual" and self.dependencies.config.resourcePrewarmScope == "disabled":
            self.dependencies.jobs.progress(job["id"], "skipped", "已停用自动资源检索", 1, 1)
            return
        if not self.dependencies.config.pansouAPIAddress:
            raise RuntimeError("PanSou 未配置，无法执行资源刷新")
        metadata = _json(job["metadata_json"])
        limit = min(20, max(1, int(metadata.get("queryLimit") or 20)))
        candidates = self.dependencies.resource_refresh_candidates(
            ignore_timing=bool(metadata.get("ignoreTiming")),
        )
        if job.get("source") == "scheduled":
            # TV gaps own a durable cadence. Do not bypass weekly standby
            # with the legacy twice-daily PanSou sweep.
            candidates = [s for s in candidates if s.get("kind") != "tv"]
        self.dependencies.jobs.progress(
            job["id"], "select", f"已评估 {len(candidates)} 个可刷新订阅",
            0, None, indeterminate=True,
        )
        external = cache_hits = handled = 0
        exhausted = False
        for subscription in candidates:
            self.dependencies.checkpoint(job["id"])
            if exhausted:
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self.record_resource_refresh(
                subscription["id"], result="running", job_id=job["id"],
                evaluated=True, started=True,
            )
            query_count = 0
            for query in self.dependencies.resource_prewarm_queries(subscription):
                self.dependencies.checkpoint(job["id"])
                cached = self.dependencies.resources.query(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]),
                )
                if cached and cached.get("expires_at") and cached["expires_at"] > iso():
                    cache_hits += 1
                    handled += 1
                    if cached.get("error_code"):
                        self.record_resource_refresh(
                            subscription["id"], result="deferred", job_id=job["id"],
                            error_code=cached["error_code"], evaluated=True,
                            next_eligible_at=utcnow() + timedelta(seconds=(
                                self.query_retry_after(cached.get("expires_at")) or 300
                            )),
                        )
                        self.defer_pansou(
                            job,
                            PansouSearchError(
                                "PanSou 查询仍处于退避期",
                                429 if cached["error_code"] == "rate_limited" else None,
                                self.query_retry_after(cached.get("expires_at")),
                            ),
                        )
                    continue
                if external >= limit:
                    exhausted = True
                    break
                result = self.dependencies.resources.schedule_fetch(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]), priority=80,
                    reason="subscription_refresh", force=False,
                )
                child = result.get("jobId")
                if not child:
                    continue
                self.dependencies.jobs.relate(
                    job["id"], "resource_fetch", child, "blocking",
                    f"PanSou · {query['title']}",
                )
                if result.get("externalQuery"):
                    external += 1
                while True:
                    self.dependencies.checkpoint(job["id"])
                    row = self.dependencies.conn.execute(
                        "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                        (child,),
                    ).fetchone()
                    if not row:
                        raise RuntimeError("资源查询子记录不存在")
                    if row["state"] == "completed":
                        handled += 1
                        if row["error_code"]:
                            cached_error = self.dependencies.resources.query(
                                "pansou", query["title"], subscription.get("kind") or "tv",
                                int(query["season"]),
                            )
                            self.record_resource_refresh(
                                subscription["id"], result="deferred", job_id=job["id"],
                                error_code=row["error_code"], evaluated=True,
                                next_eligible_at=utcnow() + timedelta(seconds=(
                                    self.query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ) or 300
                                )),
                            )
                            self.defer_pansou(
                                job,
                                PansouSearchError(
                                    "PanSou 查询失败或受到限流",
                                    429 if row["error_code"] == "rate_limited" else None,
                                    self.query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ),
                                ),
                            )
                        break
                    await self.dependencies.process_resource_fetch()
                    await asyncio.sleep(0.2)
                query_count += 1
                self.dependencies.jobs.progress(
                    job["id"], "fetch",
                    f"已处理 {external} 次 PanSou 查询，缓存命中 {cache_hits} 次",
                    external, limit, indeterminate=False,
                )
            if exhausted:
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self.record_resource_refresh(
                subscription["id"],
                result="queried" if query_count else "cached",
                skip_reason=None, job_id=job["id"], completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
        total = max(1, handled)
        self.dependencies.jobs.progress(
            job["id"], "complete",
            f"刷新完成：{external} 次 PanSou 查询，{cache_hits} 次缓存命中",
            handled, total, indeterminate=False,
        )

    @staticmethod
    def query_retry_after(expires_at: Optional[str]) -> Optional[int]:
        if not expires_at:
            return None
        try:
            expires = datetime.fromisoformat(expires_at)
            now = utcnow()
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=now.tzinfo)
            return max(60, int((expires - now).total_seconds()))
        except ValueError:
            return None

    async def share_cherry_pick(self, job: Dict[str, Any]) -> None:
        """Read one hand-pasted pack and lay the missing episodes against it.

        A 115 read is rate limited to one request a second per account, so a
        deep pack costs minutes of wall clock; that is why this is a job with
        progress rather than a request that blocks.  The walk stops at its own
        limits and says so -- a partial answer someone can see the edge of is
        better than a request that never returns.
        """

        metadata = _json(job["metadata_json"])
        url = str(metadata.get("url") or "").strip()
        subscription_id = str(job["target_id"] or "")
        if not url:
            raise _JobExecutionError("share_url_missing", "没有提供分享链接")
        subscription = next(
            (
                item for item in self.dependencies.subscriptions.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在")
        gaps = self.dependencies.manual_pack_gaps(subscription_id)
        if not gaps:
            raise _JobExecutionError(
                "no_waiting_episodes", "这部作品当前没有等待资源的集，不需要补集"
            )
        titles = self.dependencies.titles(subscription)
        from app.services.episode_identity.manual_preview import identity_pack_tasks,save_preview
        import json
        identity_tasks=identity_pack_tasks(self.dependencies.conn,subscription_id)
        drive_ids={json.loads(task['delivery_context_json'])['drive_id'] for task in identity_tasks}
        if len(drive_ids)>1:raise _JobExecutionError('identity_manual_scan_scope_changed','待补集任务的冻结账户不同，请先核对任务范围')
        drive,client=self.dependencies.drive(next(iter(drive_ids))) if drive_ids else self.dependencies.default_drive()
        self.dependencies.jobs.progress(
            job["id"], "scan", "正在读取分享目录", 0, None, indeterminate=True,
        )

        def report(visited: int, queued: int) -> None:
            self.dependencies.checkpoint(job["id"])
            self.dependencies.jobs.progress(
                job["id"], "scan",
                f"已读取 {visited} 个目录，还有 {queued} 个待读",
                visited, None, indeterminate=True,
            )

        try:
            walk = await client.walk_share(
                url,
                names_work=lambda name: names_work(name, titles),
                on_progress=report,
            )
        except Pan115AccessCodeError as exc:
            raise _JobExecutionError("access_code_invalid", str(exc)) from exc
        except Pan115ShareInvalidError as exc:
            raise _JobExecutionError(
                getattr(exc, "code", "share_invalid"), str(exc)
            ) from exc
        except Pan115ShareUncertainError as exc:
            raise _JobExecutionError("share_uncertain", str(exc)) from exc

        from app.file_work import filesystem_work
        def prepare(own, stop):
            def checkpoint():
                if stop.is_set():
                    raise InterruptedError('manual_preview_cancelled')
            own.set_progress_handler(lambda: int(stop.is_set()), 1000)
            own.execute('BEGIN IMMEDIATE')
            try:
                rows = save_preview(own, subscription, job['id'], url, drive['id'], walk['files'],
                                    walk['truncated'] is None, checkpoint)
                checkpoint()
                own.commit()
                return rows
            finally:
                own.rollback()
                own.set_progress_handler(None, 0)
        rows = await filesystem_work(self.dependencies.conn, lambda: self.dependencies.checkpoint(job['id']), prepare)
        matched = [row for row in rows if row["status"] == "matched"]
        unknown = [row for row in rows if row["status"] == "season_unknown"]
        self.dependencies.jobs.progress(
            job["id"], "scan",
            f"读完 {walk['directoriesVisited']} 个目录，"
            f"{len(gaps)} 个缺集里对上了 {len(matched)} 集",
            walk["directoriesVisited"], walk["directoriesVisited"],
            indeterminate=False,
        )
        self.dependencies.jobs.update_metadata(job["id"], {
            **metadata,
            "preview": {
                "url": url,
                "subscriptionId": subscription_id,
                "rows": rows,
                "wantedCount": len(gaps),
                "matchedCount": len(matched),
                "seasonUnknownCount": len(unknown),
                "fileCount": len(walk["files"]),
                "directoriesVisited": walk["directoriesVisited"],
                "truncated": walk["truncated"],
                "truncatedNote": SHARE_WALK_NOTES.get(walk["truncated"] or ""),
            },
        })

    async def resource_link_check(self, job: Dict[str, Any]) -> None:
        await ResourceLinkCheckJob(
            self.dependencies.jobs, self.dependencies.resources, self.dependencies.pansou_check,
            self.dependencies.checkpoint, self.defer_pansou,
        ).execute(job)

    async def resource_permanent_recheck(self, job: Dict[str, Any]) -> None:
        resource_ids = list(_json(job["metadata_json"]).get("resourceIds") or [])
        rows = self.dependencies.resources.resources_for_check(
            resource_ids, permanent_only=True
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["resource_id"], []).append(row)
        total = len(resource_ids)
        completed = 0
        for resource_id in resource_ids:
            self.dependencies.checkpoint(job["id"])
            variants = grouped.get(resource_id, [])
            if not variants:
                completed += 1
                self.dependencies.jobs.progress(
                    job["id"], "recheck",
                    f"已跳过 {completed}/{total} 个非永久失效资源",
                    completed, total,
                )
                continue
            candidates = []
            seen_codes = set()
            for variant in variants:
                code = variant.get("access_code") or ""
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                candidates.append(variant)
                if len(candidates) >= 3:
                    break
            with self.dependencies.conn:
                marks = ",".join("?" for _ in candidates)
                if candidates:
                    self.dependencies.conn.execute(
                        f"""DELETE FROM resource_link_health
                            WHERE url_hash IN ({marks})""",
                        [item["health_url_hash"] for item in candidates],
                    )
            self.dependencies.jobs.progress(
                job["id"], "pansou_recheck",
                f"正在通过 PanSou 预检第 {completed + 1}/{total} 个资源",
                completed, total,
            )
            try:
                health = await self.dependencies.pansou_check([
                    {
                        "url": item["share_url"],
                        "_access_code": item.get("access_code"),
                        "url_hash": item["health_url_hash"],
                    }
                    for item in candidates
                ])
            except PansouSearchError as exc:
                self.defer_pansou(job, exc)
            eligible = [
                item for item in candidates
                if (
                    health.get(item["health_url_hash"], {}).get("state") == "ok"
                    or (
                        health.get(item["health_url_hash"], {}).get("state") == "locked"
                        and bool(item.get("access_code"))
                    )
                )
            ]
            if not eligible:
                self.dependencies.resources.record_recheck(
                    resource_id, "pansou_blocked",
                    "PanSou 未确认链接可用，未请求 115", job["id"],
                )
                completed += 1
                self.dependencies.jobs.progress(
                    job["id"], "pansou_recheck",
                    f"已复核 {completed}/{total} 个资源",
                    completed, total,
                )
                continue
            _, client = self.dependencies.default_drive()
            restored = False
            explicit_invalid: Optional[Pan115ShareInvalidError] = None
            for candidate in eligible:
                self.dependencies.checkpoint(job["id"])
                self.dependencies.jobs.progress(
                    job["id"], "pan115_recheck",
                    "PanSou 已通过，正在执行 115 只读验证",
                    completed, total,
                )
                try:
                    await client.validate_share(candidate["health_url"])
                    self.dependencies.resources.restore_share(
                        resource_id, "115 只读验证确认分享可访问", job["id"]
                    )
                    restored = True
                    break
                except Pan115AccessCodeError as exc:
                    if candidate.get("origin_id"):
                        self.dependencies.resources.mark_origin_access_error(
                            candidate["origin_id"], str(exc)
                        )
                    self.dependencies.resources.record_recheck(
                        resource_id, "access_code_invalid", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115ShareInvalidError as exc:
                    explicit_invalid = exc
                    break
                except Pan115ShareUncertainError as exc:
                    self.dependencies.resources.record_recheck(
                        resource_id, "uncertain", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115CircuitOpenError as exc:
                    self.dependencies.jobs.finish(
                        job["id"], "waiting_retry", "115 风控保护开启，稍后继续复核",
                        failure_code="pan115_circuit_open",
                        failure_detail=str(exc),
                        next_run_at=iso(
                            utcnow() + timedelta(seconds=exc.retry_after)
                        ),
                    )
                    raise _JobDeferred() from exc
                except Pan115CredentialError:
                    self.dependencies.resources.record_recheck(
                        resource_id, "credential_invalid",
                        "115 凭证失效，未改写永久状态", job["id"],
                    )
                    raise
            if explicit_invalid:
                self.dependencies.resources.mark_share_invalid(
                    variants[0]["share_hash"], explicit_invalid.code,
                    str(explicit_invalid), source="pan115_recheck",
                    job_id=job["id"],
                )
            elif not restored:
                self.dependencies.resources.record_recheck(
                    resource_id, "not_restored",
                    "没有来源通过 115 只读验证，保留永久状态", job["id"],
                )
            self.dependencies.jobs.relate(
                job["id"], "resource_item", resource_id, "related", "永久失效资源"
            )
            completed += 1
            self.dependencies.jobs.progress(
                job["id"], "pan115_recheck",
                f"已复核 {completed}/{total} 个资源",
                completed, total,
            )

    def record_resource_refresh(self, subscription_id: str, **values: Any) -> None:
        """Keep legacy unit-test pipelines and optional integrations compatible."""

        recorder = self.dependencies.record_refresh
        if callable(recorder):
            recorder(subscription_id, **values)

    def defer_pansou(
        self, job: Dict[str, Any], exc: PansouSearchError
    ) -> None:
        attempt = int(self.dependencies.jobs.get(job["id"]).get("attempt_count") or 1)
        if attempt > 2 or (
            exc.status_code is not None and exc.status_code not in {429, 502, 503, 504}
        ):
            raise exc
        delay = int(exc.retry_after or (300 if attempt == 1 else 1800))
        self.dependencies.jobs.finish(
            job["id"], "waiting_retry", "PanSou 暂时不可用，作业稍后重试",
            failure_code="pansou_retry",
            failure_detail=str(exc),
            next_run_at=iso(utcnow() + timedelta(seconds=max(60, delay))),
        )
        raise _JobDeferred()

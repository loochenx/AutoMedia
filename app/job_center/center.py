"""Job orchestration: enqueue entry points and the per-kind handlers."""

import asyncio
import json
import re
import sqlite3
import time
import uuid
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Callable,
)

from app.pipeline_store import PipelineStore, iso, utcnow
from .pipeline_dependencies import JobPipeline
from app.services.telegram_source import TelegramSourceService
from app.profiling import aspan
from app.services.pan115_guard import (
    failure_code_for,
    safe_error_text,
)
from app.job_center.operations import OPERATIONS_BY_ID
from app.services.pansou import PansouSearchError
from app.services.local_media import LocalMediaWrites
from app.services.season_alias import (
    AliasCandidate,
    AliasRuleStore,
)
from app.services.temp_import import (
    TempPan115Client,
)
from app.services.temp_import_run import TempImportRun, TempImportRunDependencies

from .constants import (
    _CancelledAtCheckpoint,
    _JobDeferred,
    _json,
    logger,
    pipeline_title,
)
from .inventory_context import frozen_metadata
from .store import JobStore
from .capabilities import JobExecution
from .asset_jobs import AssetCatalogJobs, AssetCatalogDependencies
from .video_size_maintenance import VideoSizeMaintenanceJobs
from .video_size_jobs import VideoSizeJobs
from .presentation_jobs import PresentationJobs
from .delivery_size_intents import DeliverySizeIntents


from .metadata_jobs import MetadataJobs, MetadataJobsDependencies
from .telegram_jobs import TelegramJobs, TelegramJobsDependencies
from .resources_jobs import ResourceJobs, ResourceJobsDependencies
from .subscriptions_jobs import SubscriptionJobs, SubscriptionJobsDependencies
from .temp_import_jobs import TempImportJobs, TempImportJobsDependencies
from .temp_organize_jobs import TempOrganizeJobs, TempOrganizeJobsDependencies
from .strm_jobs import StrmJobs, StrmJobsDependencies
from .aliases_jobs import AliasJobs, AliasJobsDependencies
from .episode_identity_jobs import EpisodeIdentityJobs, EpisodeIdentityJobDependencies
from .execution_utils import _run_with_progress_timeout as _run_with_progress_timeout


class JobCenter:
    @property
    def episode_identity_jobs(self) -> EpisodeIdentityJobs:
        return EpisodeIdentityJobs(EpisodeIdentityJobDependencies(
            self.conn,self.store,self._checkpoint,self.pipeline.tmdb,
        ))

    def enqueue_episode_metadata(self, tmdb_id: int, source: str = 'scheduled') -> dict:
        if type(tmdb_id) is not int or tmdb_id < 1:
            raise ValueError('metadata_job_target_invalid')
        return self._public(self.store.enqueue(
            module='resources',kind='episode_metadata_sync',title='同步剧集编号资料',source=source,
            target_type='episode_tmdb',target_id=str(tmdb_id),mode='identity_metadata',priority=35,
            progress_unit='季',indeterminate=True,
        ))

    @property
    def local_writes(self) -> LocalMediaWrites:
        return LocalMediaWrites(self.conn, self.pipeline.config)

    @property
    def metadata_jobs(self) -> MetadataJobs:
        return MetadataJobs(
            MetadataJobsDependencies(
                writes=self.local_writes,
                catalog_jobs=self.asset_catalog,
                checkpoint=self._checkpoint,
                config=self.pipeline.config,
                inventory=self.pipeline.snapshots,
                jobs=self.store,
                series_status_max_age=self.SERIES_STATUS_MAX_AGE,
                tmdb=self.pipeline.tmdb,
            )
        )

    @property
    def telegram_jobs(self) -> TelegramJobs:
        return TelegramJobs(
            TelegramJobsDependencies(
                checkpoint=self._checkpoint,
                classify_collected_resources=self.pipeline.classify_collected_resources,
                conn=self.conn,
                jobs=self.store,
                telegram=self.telegram,
            )
        )

    @property
    def resources_jobs(self) -> ResourceJobs:
        return ResourceJobs(
            ResourceJobsDependencies(
                aliases=self.pipeline.season_aliases,
                checkpoint=self._checkpoint,
                config=self.pipeline.config,
                conn=self.conn,
                default_drive=self.pipeline.default_drive,
                jobs=self.store,
                manual_pack_gaps=self.pipeline.manual_pack_gaps,
                pansou_check=self.pipeline.check_links,
                process_resource_fetch=self.pipeline.process_resource_fetch,
                resource_prewarm_queries=self.pipeline.resource_prewarm_queries,
                resource_refresh_candidates=self.pipeline.resource_refresh_candidates,
                record_refresh=self.pipeline.record_resource_refresh,
                resources=self.pipeline.resources,
                subscriptions=self.pipeline.subscription_repo,
                titles=self.pipeline.titles,
            )
        )

    @property
    def subscriptions_jobs(self) -> SubscriptionJobs:
        return SubscriptionJobs(
            SubscriptionJobsDependencies(
                checkpoint=self._checkpoint,
                conn=self.conn,
                enqueue_prewarm=self.enqueue_prewarm,
                enqueue_series_status=self.enqueue_series_status,
                jobs=self.store,
                inventory=self.pipeline.snapshots,
                prewarm_allowed=self.pipeline.prewarm_allowed,
                prewarm_subscription=self.pipeline.prewarm_subscription,
                process_resource_fetch=self.pipeline.process_resource_fetch,
                recent_resource_jobs=self._recent_resource_jobs,
                reconcile_subscription=self.pipeline.reconcile_subscription,
                record_resource_refresh=self._record_resource_refresh,
                resources=self.pipeline.resources,
                subscriptions=self.pipeline.subscription_repo,
                task_store=self.pipeline.store,
                task_title=pipeline_title,
            )
        )

    @property
    def temp_import_jobs(self) -> TempImportJobs:
        return TempImportJobs(
            TempImportJobsDependencies(
                aliases=self.pipeline.season_aliases,
                category=self.pipeline.category,
                local_writes=self.local_writes,
                enqueue_scan=self.asset_catalog.enqueue_scan,
                checkpoint=self._checkpoint,
                config=self.pipeline.config,
                conn=self.conn,
                default_drive=self.pipeline.default_drive,
                enqueue_inventory_scan=self.enqueue_inventory_scan,
                jobs=self.store,
                organizer=self.pipeline.organizer,
                scrape_metadata=self._metadata_scrape,
                subscriptions=self.pipeline.subscription_repo,
                temp_claim=self._temp_claim,
                temp_import_batch_folders=self.TEMP_IMPORT_BATCH_FOLDERS,
                temp_import_batch_max_directories=self.TEMP_IMPORT_BATCH_MAX_DIRECTORIES,
                temp_import_run=self.temp_import_run,
                temp_repoint_tasks=self._temp_repoint_tasks,
                tmdb=self.pipeline.tmdb,
            )
        )

    @property
    def temp_organize_jobs(self) -> TempOrganizeJobs:
        return TempOrganizeJobs(
            TempOrganizeJobsDependencies(
                category=self.pipeline.category,
                local_writes=self.local_writes,
                checkpoint=self._checkpoint,
                config=self.pipeline.config,
                conn=self.conn,
                enqueue_scan=self.asset_catalog.enqueue_scan,
                enqueue_metadata_scrape=self.enqueue_metadata_scrape,
                enqueue_strm_generate=self.enqueue_strm_generate,
                jobs=self.store,
                organizer=self.pipeline.organizer,
                season_dir_re=self._SEASON_DIR_RE,
                subscriptions=self.pipeline.subscription_repo,
                task_store=self.pipeline.store,
                temp_cleanup_max_depth=self.TEMP_CLEANUP_MAX_DEPTH,
                temp_cleanup_max_directories=self.TEMP_CLEANUP_MAX_DIRECTORIES,
                temp_drive=self._temp_drive,
                temp_organize_max_writes=self.TEMP_ORGANIZE_MAX_WRITES,
                temp_organize_report_limit=self.TEMP_ORGANIZE_REPORT_LIMIT,
                temp_sidecar_extensions=self.TEMP_SIDECAR_EXTENSIONS,
                titles=self.pipeline.titles,
            )
        )

    @property
    def strm_jobs(self) -> StrmJobs:
        return StrmJobs(
            StrmJobsDependencies(
                local_writes=self.local_writes,
                checkpoint=self._checkpoint,
                config=self.pipeline.config,
                conn=self.conn,
                default_drive=self.pipeline.default_drive,
                jobs=self.store,
                retry_task=self.pipeline.retry_task,
                enqueue_scan=self.asset_catalog.enqueue_scan,
                task_title=pipeline_title,
                temp_drive=self._temp_drive,
            )
        )

    @property
    def aliases_jobs(self) -> AliasJobs:
        return AliasJobs(
            AliasJobsDependencies(
                checkpoint=self._checkpoint,
                conn=self.conn,
                jobs=self.store,
                max_siblings=self._MAX_SIBLINGS,
                refresh_awaiting_selection_candidates=self.pipeline.refresh_awaiting_selection_candidates,
                resources=self.pipeline.resources,
                subscriptions=self.pipeline.subscription_repo,
                task_store=self.pipeline.store,
                tmdb=self.pipeline.tmdb,
            )
        )

    @property
    def local_inventory(self) -> bool:
        return (
            self.pipeline.config.inventory.get("source")
            == "filesystem"
        )

    def __init__(
        self, conn: sqlite3.Connection, pipeline: JobPipeline, telegram: TelegramSourceService,
        *, recover_sync_jobs: Callable[[], int] | None = None,
        recover_index_channels: Callable[[], int] | None = None,
    ):
        self.conn = conn
        self.pipeline = pipeline
        self.telegram = telegram
        self.recover_sync_jobs = recover_sync_jobs
        self.recover_index_channels = recover_index_channels
        self.store = JobStore(conn)
        self.asset_catalog = AssetCatalogJobs(
            AssetCatalogDependencies(
                conn=self.conn,
                jobs=self.store,
                public=self._public,
                checkpoint=self._checkpoint,
                configured_root=lambda: str(self.pipeline.config.localMediaRoot),
            )
        )
        execution = JobExecution(
            conn=self.conn,
            jobs=self.store,
            checkpoint=lambda job_id: self._checkpoint(job_id),
            public=lambda result: self._public(result),
            config=lambda: self.pipeline.config,
        )
        self.video_sizes = VideoSizeJobs(execution)
        self.video_size_maintenance = VideoSizeMaintenanceJobs(
            execution,
            self.video_sizes.context,
            reconcile_confirmed=lambda *args: self.delivery_size_intents.reconcile_confirmed(*args),
        )
        self.presentation = PresentationJobs(execution)
        self.delivery_size_intents = DeliverySizeIntents(execution)
        self.temp_import_run = TempImportRun(
            TempImportRunDependencies(
                execution=execution,
                tmdb=lambda: self.pipeline.tmdb,
                subscriptions=lambda: self.pipeline.subscription_repo.fetch_all(True),
                category=lambda value: self.pipeline.category(value),
                organize=lambda *args, **kwargs: self.pipeline.organizer.organize_task_file(
                    *args, **kwargs
                ),
                applied_aliases=lambda tmdb_id: self.pipeline.season_aliases.applied_map(tmdb_id),
                temp_drive=self._temp_drive,
                temp_claim=self._temp_claim,
                temp_dir_exists=self._temp_dir_exists,
            )
        )
        self.worker_task: Optional[asyncio.Task] = None
        self.worker_tasks: Dict[str, List[asyncio.Task]] = {}
        self._pansou_lock = asyncio.Lock()
        self._telegram_lock = asyncio.Lock()
        # 不能用 0.0 当「还没清理过」：time.monotonic() 数的是开机以来的
        # 秒数，一台刚起来的机器读出来就是个小数字，减 0 之后小于间隔，
        # 于是「从没跑过」被当成「刚跑过」，开机后头五分钟一次都不清。
        self._pruned_at: float = float("-inf")
        self.closed = False

    def start(self) -> None:
        if any(not task.done() for tasks in self.worker_tasks.values() for task in tasks):
            return
        if self.recover_sync_jobs is not None:
            recovered_sync = self.recover_sync_jobs()
            if recovered_sync:
                logger.info("Recovered %s Telegram sync child jobs", recovered_sync)
        if self.recover_index_channels is not None:
            recovered_index = self.recover_index_channels()
            if recovered_index:
                logger.info("Recovered %s Telegram recent-index channels", recovered_index)
        replaced = self.store.supersede_legacy_recent_indexes("v2")
        recovered = self.store.recover()
        compacted = self.store.compact_queued_automatic()
        if recovered:
            logger.info("Recovered %s unified jobs", recovered)
        if compacted:
            logger.info("Coalesced %s duplicate automatic jobs", compacted)
        self.closed = False
        self.worker_tasks = {
            "system": [asyncio.create_task(self._worker("system"), name="job-system")],
            "resources": [asyncio.create_task(self._worker("resources"), name="job-resources")],
            # Asset scanning and Telegram are independent integrations. Two slots keep a
            # large Telegram import from delaying the local media snapshot.
            "sync": [
                asyncio.create_task(self._worker("sync"), name="job-sync-1"),
                asyncio.create_task(self._worker("sync"), name="job-sync-2"),
            ],
        }
        # Compatibility for readiness checks and older callers.
        self.worker_task = self.worker_tasks["system"][0]
        if replaced:
            self.enqueue_telegram_recent_index("migration")
            logger.info(
                "Queued a clean Telegram recent index after replacing %s legacy jobs", replaced
            )

    async def stop(self) -> None:
        self.closed = True
        tasks = [task for group in self.worker_tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.worker_tasks = {}
        self.worker_task = None

    def enqueue_runtime_maintenance(self) -> dict:
        # One active owner; the scheduler does not perform health, notification
        # or cleanup I/O. Low priority keeps interactive work responsive.
        return self._public(
            self.store.enqueue(
                module="system",
                kind="runtime_maintenance",
                title="运行维护",
                source="scheduled",
                target_type="runtime",
                target_id="singleton",
                mode="periodic",
                priority=100,
                progress_total=3,
                progress_unit="阶段",
            )
        )

    def enqueue_resource_reparse(self) -> dict:
        from app.pipeline_store_common import parse_iso
        recent = self.store.recent_for_target("resource_reparse", "2", limit=1)
        if recent:
            last = recent[0]
            updated = parse_iso(last.get("updated_at"))
            # A cancelled repair stays available for explicit retry. Persistent
            # failure cooldown also survives worker and NAS restarts.
            if last["state"] == "cancelled" or (
                last["state"] == "failed" and updated and updated > utcnow() - timedelta(hours=1)
            ):
                return self._public({"job": last, "deduplicated": True})
        return self._public(self.store.enqueue(
            module="resources", kind="resource_reparse", title="校正资源编号", source="scheduled",
            target_type="parser", target_id="2", mode="repair", priority=10, progress_unit="来源"))

    async def _resource_reparse(self, job: dict) -> None:
        from app.file_work import filesystem_work
        from app.resource_catalog import ResourceCatalog
        from app.services.resource_reparse import reparse_page
        from app.services.episode_eligibility import EpisodeEligibility
        from app.services.resource_parsing import PARSER_VERSION
        processed = 0
        while True:
            count = await filesystem_work(self.conn, lambda: self._checkpoint(job["id"]), reparse_page)
            processed += count
            self.store.progress(job["id"], "parse", "按来源核对资源编号", processed, None)
            if not count:
                break

        def finish(conn, stop):
            catalog = ResourceCatalog(conn)
            needs_alias = []
            for row in conn.execute("SELECT * FROM subscription WHERE enabled=1 AND archived_at IS NULL").fetchall():
                if stop.is_set():
                    return []
                subscription = dict(row)
                catalog.classify_for_subscription(subscription)
                EpisodeEligibility(conn).reconcile(subscription["id"])
                PipelineStore(conn).wake_waiting_resources(subscription["tmdb_id"], subscription["kind"])
                if catalog.unmapped_publisher_seasons(subscription):
                    needs_alias.append(subscription["id"])
            return needs_alias

        needs_alias = await filesystem_work(self.conn, lambda: self._checkpoint(job["id"]), finish)
        for subscription_id in needs_alias:
            self.enqueue_season_alias_probe(subscription_id, "auto")
        self._checkpoint(job["id"])
        with self.conn:
            self.conn.execute("UPDATE resource_parse_state SET complete=1,updated_at=? WHERE version=?",
                              (iso(), PARSER_VERSION))

    async def _runtime_maintenance(self, job: dict) -> None:
        self._checkpoint(job["id"])
        await self.pipeline._refresh_pansou_health_if_due(utcnow())
        self._checkpoint(job["id"])
        self.pipeline._prune_caches_if_due()
        self.pipeline._prune_task_events_if_due()
        self.asset_catalog.prune_scan_evidence()
        self._checkpoint(job["id"])
        await self.pipeline._flush_ingest_notices()

    def enqueue_inventory_scan(self, source: str = "manual", force: bool = True) -> Dict[str, Any]:
        root_id = self.pipeline.config.inventory.get("rootId")
        if not root_id:
            raise ValueError("请先登记本地媒体目录")
        return self.asset_catalog.enqueue_scan(root_id, source)

    def enqueue_reconcile(
        self,
        subscription_id: Optional[str] = None,
        source: str = "manual",
        prewarm_after_reconcile: bool = False,
    ) -> Dict[str, Any]:
        title = "全部订阅缺集核对" if not subscription_id else "订阅缺集核对"
        return self._public(
            self.store.enqueue(
                module="system",
                kind="subscription_reconcile",
                title=title,
                source=source,
                target_type="subscription",
                target_id=subscription_id or "all",
                mode="reconcile",
                priority=20 if source == "manual" else 50,
                metadata={
                    "prewarmAfterReconcile": bool(prewarm_after_reconcile),
                },
                progress_unit="订阅",
                indeterminate=True,
            )
        )

    def enqueue_prewarm(
        self,
        subscription_id: str,
        source: str = "manual",
        reason: str = "manual",
        force: bool = True,
    ) -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="resource_prewarm",
                title="资源预热",
                source=source,
                target_type="subscription",
                target_id=subscription_id,
                mode=reason,
                priority=20 if source == "manual" else 80,
                metadata={"reason": reason, "force": bool(force)},
                progress_unit="查询",
                indeterminate=True,
            )
        )

    def enqueue_subscription_restart(
        self,
        subscription_id: str,
        source: str = "manual",
    ) -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="system",
                kind="subscription_restart",
                title="重新执行订阅流程",
                source=source,
                target_type="subscription",
                target_id=subscription_id,
                mode="full",
                priority=20 if source == "manual" else 50,
                metadata={"forcePansou": True},
                progress_total=4,
                progress_unit="阶段",
            )
        )

    def enqueue_resource_refresh(
        self,
        source: str = "scheduled",
    ) -> Dict[str, Any]:
        """Create the single, budgeted refresh owner for all subscriptions."""

        return self._public(
            self.store.enqueue(
                module="resources",
                kind="subscription_resource_refresh",
                title="PanSou 订阅资源刷新",
                source=source,
                target_type="subscription_refresh",
                target_id="eligible",
                # The dedupe key intentionally stays identical for scheduled and
                # manual invocations so a click cannot create a concurrent sweep.
                mode="conditional",
                priority=20 if source == "manual" else 80,
                metadata={"ignoreTiming": source == "manual", "queryLimit": 20},
                progress_total=20,
                progress_unit="查询",
            )
        )

    def enqueue_resource_search(
        self,
        task_id: str,
        query: str,
        media_kind: str,
        season: int,
        source: str = "subscription",
    ) -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="pansou_search",
                title=f"PanSou 检索 · {query}",
                source=source,
                target_type="pipeline_task",
                target_id=task_id,
                mode=f"{media_kind}:S{int(season or 0)}:{query}",
                priority=10 if source == "manual" else 60,
                metadata={
                    "query": query,
                    "mediaKind": media_kind,
                    "season": int(season or 0),
                    "taskId": task_id,
                },
                progress_total=1,
                progress_unit="查询",
            )
        )

    def enqueue_telegram_sync(
        self,
        channel_id: str,
        mode: str,
        source: str = "manual",
    ) -> Dict[str, Any]:
        if mode == "recent_full":
            return self.enqueue_telegram_recent_index(source, channel_id)
        title = {
            "backfill": "Telegram 30 天回溯",
        }.get(mode, "Telegram 增量同步")
        return self._public(
            self.store.enqueue(
                module="sync",
                kind="telegram_sync",
                title=title,
                source=source,
                target_type="telegram_channel",
                target_id=channel_id,
                mode=mode,
                priority=20 if source == "manual" else 50,
                metadata={"mode": mode},
                progress_unit="消息",
                indeterminate=True,
            )
        )

    def enqueue_telegram_recent_index(
        self,
        source: str = "manual",
        channel_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        since_at = iso(utcnow() - timedelta(days=30))
        return self._public(
            self.store.enqueue(
                module="sync",
                kind="telegram_recent_index",
                title=(
                    "Telegram 近 30 天全部 115 资源入库"
                    if not channel_id
                    else "Telegram 近 30 天 115 资源入库"
                ),
                source=source,
                target_type="telegram_channel",
                target_id=channel_id or "enabled",
                mode="recent_30d",
                priority=30 if source == "manual" else 60,
                metadata={
                    "sinceAt": since_at,
                    "channelId": channel_id,
                    "extractorVersion": "v2",
                },
                progress_unit="消息",
                indeterminate=True,
            )
        )

    def enqueue_telegram_access_code_backfill(
        self,
        source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_backfill_candidates()
        result = self.store.enqueue(
            module="sync",
            kind="telegram_access_code_backfill",
            title="Telegram 缺失访问码回补",
            source=source,
            target_type="telegram_access_code",
            target_id="all",
            mode="existing_origins",
            priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"],
                "cursor": 0,
                "missingOrigins": candidates["missingOrigins"],
                "recoverableMessages": candidates["recoverableMessages"],
                "processed": 0,
                "recovered": 0,
                "noCode": 0,
                "unavailable": 0,
                "failed": 0,
            },
            progress_total=candidates["recoverableMessages"],
            progress_unit="消息",
        )
        payload = self._public(result)
        payload.update(
            {
                "missingOrigins": candidates["missingOrigins"],
                "recoverableMessages": candidates["recoverableMessages"],
            }
        )
        return payload

    def enqueue_telegram_access_code_reconcile(
        self,
        source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_reconcile_candidates()
        result = self.store.enqueue(
            module="sync",
            kind="telegram_access_code_reconcile",
            title="Telegram 多网盘访问码复核",
            source=source,
            target_type="telegram_access_code",
            target_id="all",
            mode="existing_origins",
            priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"],
                "cursor": 0,
                "originCount": candidates["originCount"],
                "messageCount": candidates["messageCount"],
                "processed": 0,
                "corrected": 0,
                "cleared": 0,
                "review": 0,
                "unavailable": 0,
                "failed": 0,
            },
            progress_total=candidates["messageCount"],
            progress_unit="消息",
        )
        payload = self._public(result)
        payload.update(
            {
                "originCount": candidates["originCount"],
                "messageCount": candidates["messageCount"],
            }
        )
        return payload

    def enqueue_index_clear(
        self, channel_id: Optional[str], source: str = "manual"
    ) -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="sync",
                kind="telegram_index_clear",
                title="Telegram 频道索引清理",
                source=source,
                target_type="telegram_channel",
                target_id=channel_id or "all",
                priority=20,
                metadata={},
                progress_total=1,
                progress_unit="项",
            )
        )

    def enqueue_batch_retry(
        self, task_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in task_ids))[:100]
        key = ",".join(sorted(unique))
        return self._public(
            self.store.enqueue(
                module="system",
                kind="batch_retry",
                title="批量重试媒体任务",
                source=source,
                target_type="pipeline_batch",
                target_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty",
                priority=20,
                metadata={"taskIds": unique},
                progress_total=len(unique),
                progress_unit="任务",
            )
        )

    def enqueue_strm_rebuild(self, source: str = "manual") -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="system",
                kind="strm_rebuild",
                title="重建 STRM 文件",
                source=source,
                target_type="strm_library",
                target_id="all",
                priority=20,
                metadata={},
                progress_total=1,
                progress_unit="文件",
            )
        )

    def enqueue_series_status(self, source: str = "manual") -> Dict[str, Any]:
        return self._public(
            self.store.enqueue(
                module="system",
                kind="series_status",
                title="更新剧集播出状态",
                source=source,
                target_type="library",
                target_id="all",
                priority=30,
                metadata={},
                progress_total=1,
                progress_unit="部",
            )
        )

    def enqueue_temp_organize(
        self, source: str = "manual", *, preview: bool = False
    ) -> Dict[str, Any]:
        """整理 115 临时目录，或者先只把要做的事说一遍。

        ``preview`` 一个字节都不写：认领、集号、去重判定全跑，删除、改名、
        搬运、改任务、排后续作业一概不做。它会删文件，所以「先看一眼」这条
        路必须存在。
        """
        return self._public(
            self.store.enqueue(
                module="system",
                kind="temp_organize",
                title="整理 115 临时目录（预演）" if preview else "整理 115 临时目录",
                source=source,
                target_type="cloud_temp_dir",
                target_id="all",
                mode="preview" if preview else None,
                priority=20,
                metadata={},
                progress_total=1,
                progress_unit="文件",
            )
        )

    def _temp_drive(self) -> Tuple[Dict[str, Any], TempPan115Client]:
        return self.temp_import_jobs.temp_drive()

    TEMP_IMPORT_BATCH_FOLDERS = 50
    TEMP_IMPORT_BATCH_MAX_DIRECTORIES = 1000

    async def temp_import_sources(self) -> Dict[str, Any]:
        return await self.temp_import_jobs.temp_import_sources()

    def enqueue_temp_import_preview(
        self,
        source_folder: str = "",
        after: str = "",
        carry_from: str = "",
    ) -> Dict[str, Any]:
        if "/" in source_folder or source_folder in {".", ".."} or len(source_folder) > 255:
            raise ValueError("请选择人工入库目录中的一个子目录")
        if "/" in after or len(after) > 255:
            raise ValueError("下一批位置无效")
        if len(carry_from) > 64:
            raise ValueError("原预演编号无效")
        return self._public(
            self.store.enqueue(
                module="system",
                kind="temp_import_preview",
                title="人工视频入库预演",
                source="manual",
                target_type="cloud_temp_manual",
                target_id="all",
                priority=20,
                metadata={
                    "revision": 0,
                    "groups": [],
                    "files": [],
                    "sourceFolder": source_folder,
                    "after": after,
                    "carryFrom": carry_from,
                },
                progress_unit="文件",
                indeterminate=True,
            )
        )

    def temp_import_view(self, preview_id: str, offset: int = 0, limit: int = 50) -> Dict[str, Any]:
        return self.temp_import_jobs.temp_import_view(preview_id, offset, limit)

    async def _temp_import_preview(self, job: Dict[str, Any]) -> None:
        return await self.temp_import_jobs.temp_import_preview(job)

    async def prepare_temp_import(
        self,
        *,
        preview_id: str,
        revision: int,
        choices: Dict[str, Any],
        initial: bool = False,
    ) -> Dict[str, Any]:
        return await self.temp_import_jobs.prepare_temp_import(
            preview_id=preview_id, revision=revision, choices=choices, initial=initial
        )

    @staticmethod
    async def _temp_dir_exists(client: TempPan115Client, path: str) -> bool:
        return await TempImportJobs.temp_dir_exists(client, path)

    def enqueue_temp_import_apply(
        self,
        preview_id: str,
        revision: int,
        choices: Dict[str, Any],
    ) -> Dict[str, Any]:
        preview = self.store.get(preview_id)
        if preview["kind"] != "temp_import_preview" or preview["state"] != "succeeded":
            raise ValueError("预演尚未完成")
        data = _json(preview["metadata_json"])
        if int(data.get("revision") or 0) != int(revision):
            raise ValueError("预演版本已变化，请刷新后重试")
        if json.dumps(data.get("choices"), sort_keys=True) != json.dumps(choices, sort_keys=True):
            raise ValueError("选择已变化，请先更新预演并核对回收站预告")
        if data.get("applyJobId"):
            raise ValueError("本次预演已经提交入库")
        ready = [row for row in data.get("files") or [] if row["status"] == "ready"]
        if not ready:
            raise ValueError("没有可入库的视频")
        result = self._public(
            self.store.enqueue(
                module="system",
                kind="temp_import_apply",
                title="人工视频入库",
                source="manual",
                target_type="cloud_temp_import",
                target_id=preview_id,
                priority=20,
                metadata={
                    "previewId": preview_id,
                    "revision": revision,
                    "groups": data["groups"],
                    "files": data["files"],
                    "postprocess": {},
                },
                progress_total=len(ready),
                progress_unit="文件",
            )
        )
        data["applyJobId"] = result["jobId"]
        self.store.update_metadata(preview_id, data)
        return result

    async def _temp_import_apply(self, job: Dict[str, Any]) -> None:
        return await self.temp_import_jobs.temp_import_apply(job)

    GENERATE_MODES = ("preview", "apply", "takeover")
    GENERATE_TITLES = {
        "preview": "全量生成 STRM（预览）",
        "apply": "全量生成 STRM",
        "takeover": "接管 STRM",
    }

    def _frozen_followup_public(self, result: dict, inventory_context: Optional[dict]) -> Dict[str, Any]:
        # Never silently merge a scoped follow-up into work frozen for another
        # root/account, or into an older unbound request for the same scope.
        if inventory_context is not None:
            stored = _json(result["job"]["metadata_json"]).get("inventoryContext")
            if stored != inventory_context:
                raise ValueError("followup_inventory_context_conflict")
        return self._public(result)

    def enqueue_strm_generate(
        self,
        source: str = "manual",
        *,
        mode: str = "preview",
        subpath: Optional[str] = None,
        inventory_context: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Rebuild — or first just describe — the local tree from the 115 folder.

        Unlike ``strm_rebuild``, which can only rewrite files that already
        exist, this walks the cloud and sees what the local tree is missing,
        what points somewhere stale, and what has nothing behind it any more.

        ``preview`` writes no media files.  ``apply`` repairs only what this
        service wrote or never wrote at all; ``takeover`` additionally claims
        files another tool wrote, which is a decision about who owns the
        library rather than a repair, so it takes its own mode.  ``subpath``
        limits the whole run to one folder under the cloud media directory —
        enough to try a takeover on a single show before committing to it.
        """
        if mode not in self.GENERATE_MODES:
            raise ValueError(f"unsupported generate mode: {mode}")
        scope = (subpath or "").strip().strip("/")
        return self._frozen_followup_public(
            self.store.enqueue(
                module="system",
                kind="strm_generate",
                title=self.GENERATE_TITLES[mode],
                source=source,
                target_type="strm_library",
                target_id=scope or "all",
                mode=mode,
                priority=20,
                metadata=frozen_metadata({"subpath": scope} if scope else {}, inventory_context),
                progress_total=1,
                progress_unit="目录",
            ), inventory_context,
        )

    def enqueue_metadata_scrape(
        self,
        *,
        tmdb_id: Optional[int] = None,
        kind: Optional[str] = None,
        media_dir: Optional[str] = None,
        force: bool = False,
        source: str = "manual",
        inventory_context: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Queue a scrape for one folder, or for the whole media root.

        A series lands here once per episode.  Keying the dedupe on the TMDB id
        rather than the task means the thirty episodes of one season collapse
        into the single folder-level job they actually describe.
        """
        if tmdb_id is None:
            return self._frozen_followup_public(
                self.store.enqueue(
                    module="system",
                    kind="metadata_scrape",
                    title="重建媒体元数据",
                    source=source,
                    target_type="metadata_library",
                    target_id="all",
                    mode="force" if force else "sweep",
                    priority=20,
                    metadata=frozen_metadata({"force": bool(force)}, inventory_context),
                    progress_total=1,
                    progress_unit="条目",
                ), inventory_context,
            )
        media_kind = "movie" if kind == "movie" else "tv"
        return self._frozen_followup_public(
            self.store.enqueue(
                module="system",
                kind="metadata_scrape",
                title="刮削媒体元数据",
                source=source,
                target_type="metadata_item",
                target_id=f"{media_kind}:{int(tmdb_id)}",
                mode="force" if force else "item",
                priority=30,
                metadata=frozen_metadata({
                    "tmdbId": int(tmdb_id),
                    "kind": media_kind,
                    "dir": media_dir,
                    "force": bool(force),
                }, inventory_context),
                progress_total=1,
                progress_unit="条目",
            ), inventory_context,
        )

    def enqueue_resource_check(
        self,
        resource_ids: Iterable[str],
        *,
        force: bool = False,
        source: str = "manual",
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:50]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="resource_link_check",
                title="资源链接检测",
                source=source,
                target_type="resource_batch",
                target_id=target,
                mode="force" if force else "cached",
                priority=20,
                metadata={"resourceIds": unique, "force": bool(force)},
                progress_total=len(unique),
                progress_unit="资源",
            )
        )

    def enqueue_share_scan(
        self,
        subscription_id: str,
        url: str,
        source: str = "manual",
    ) -> Dict[str, Any]:
        """Read a hand-pasted pack and work out which missing episode is which.

        The scan only reads.  Nothing is received, and no resource record is
        written -- the job exists to produce the table a person confirms, and
        its result lives in the job's own metadata until they do.
        """

        title = "手动补集扫描"
        subscription = next(
            (
                item
                for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if subscription:
            title = f"手动补集扫描 · {subscription['title']}"
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="share_cherry_pick",
                title=title,
                source=source,
                target_type="subscription",
                target_id=subscription_id,
                # Pasting a second link while the first is still being read is a
                # new question, not a repeat of the old one.
                mode=str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
                priority=10,
                metadata={"url": url, "subscriptionId": subscription_id},
                progress_total=None,
                progress_unit="目录",
                indeterminate=True,
            )
        )

    def enqueue_season_alias_probe(
        self,
        subscription_id: str,
        source: str = "auto",
        sibling_tmdb_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """去查一部剧的发布组季号该怎么翻译成 TMDB 的坐标。

        ``classify_for_subscription`` 里绝不能直接打 TMDB——它在分类循环里跑，
        一次要过几百条资源。缺映射时那边只记一个标记，由这个作业收尾。

        带 ``sibling_tmdb_id`` 是另一回事：人在弹窗里指着一个同族条目说「按它的
        编号来」。**换个 ``mode``**——去重键是 ``kind:target_type:target_id:mode``，
        不换的话它会和正在跑的「重新探测」互相顶掉，映射两个不同条目也会串成
        一个。

        人点的「重新探测」「换剧集组」（``source="manual"``）也换 ``mode``：分类
        循环排的自动探测可能正排着或正跑着，并进去就按自动模式跑——旧组写下的
        别名不撤、已定的季号不重判，人点了等于没点。键里再带上人选的剧集组：
        正在跑的那次可能已经读过旧选择，换了组就得另排一次；选择没变，连点几下
        还是同一个作业。lane 只有一个 worker，同一部剧的几次探测挨个跑。
        """

        title = "剧集映射探测"
        subscription = next(
            (
                item
                for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if subscription:
            title = f"剧集映射探测 · {subscription['title']}"
        metadata: Dict[str, Any] = {"subscriptionId": subscription_id}
        mode = "tmdb_group"
        if sibling_tmdb_id:
            metadata["siblingTmdbId"] = int(sibling_tmdb_id)
            mode = f"tmdb_sibling:{int(sibling_tmdb_id)}"
            title = f"剧集映射 · 按《{self._sibling_title(subscription, sibling_tmdb_id)}》的编号"
        elif source == "manual":
            rule = (
                AliasRuleStore(self.conn).get(int(subscription["tmdb_id"]))
                if subscription
                else None
            )
            choice = (
                (rule.get("group_id") or "none")
                if rule and rule.get("chosen_by") == "user"
                else "machine"
            )
            mode = f"tmdb_group:manual:{choice}"
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="season_alias_probe",
                title=title,
                source=source,
                target_type="subscription",
                target_id=subscription_id,
                mode=mode,
                priority=30,
                metadata=metadata,
                progress_total=None,
                progress_unit="季",
                indeterminate=True,
            )
        )

    def _sibling_title(self, subscription: Optional[Dict[str, Any]], sibling_tmdb_id: int) -> str:
        return self.aliases_jobs.sibling_title(subscription, sibling_tmdb_id)

    def enqueue_permanent_recheck(
        self, resource_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:20]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(
            self.store.enqueue(
                module="resources",
                kind="resource_permanent_recheck",
                title="永久失效资源复核",
                source=source,
                target_type="resource_batch",
                target_id=target,
                mode="pansou_then_pan115",
                priority=20,
                metadata={"resourceIds": unique},
                progress_total=len(unique),
                progress_unit="资源",
            )
        )

    def enqueue_operation(self, operation_id: str, source: str) -> Dict[str, Any]:
        """把目录表里的一条排进队列。

        调度循环、页面上的「立即运行」、以及首页与配置中心保留的快捷入口，
        走的都是这一个方法——「同一个动作只有一条排队路径」就靠它成立。
        """
        operation = OPERATIONS_BY_ID.get(operation_id)
        if operation is None:
            raise KeyError(operation_id)
        return self._OPERATION_ENQUEUE[operation_id](self, source)

    # 目录表只说「它是什么」，这里说「怎么把它排进去」。分成两处是因为
    # 目录表要能被路由层和测试单独读，不该拖着整个 JobCenter 一起导入。
    _OPERATION_ENQUEUE: Dict[str, Callable[["JobCenter", str], dict]] = {
        "subscription.reconcile": lambda self, source: self.enqueue_reconcile(None, source),
        "resource.refresh": lambda self, source: self.enqueue_resource_refresh(source),
        "temp.organize.preview": lambda self, source: self.enqueue_temp_organize(
            source, preview=True
        ),
        "temp.organize": lambda self, source: self.enqueue_temp_organize(source),
        "strm.rebuild": lambda self, source: self.enqueue_strm_rebuild(source),
        "strm.generate.preview": lambda self, source: self.enqueue_strm_generate(
            source, mode="preview"
        ),
        "strm.generate.apply": lambda self, source: self.enqueue_strm_generate(
            source, mode="apply"
        ),
        "metadata.rebuild": lambda self, source: self.enqueue_metadata_scrape(
            force=False, source=source
        ),
        "metadata.force": lambda self, source: self.enqueue_metadata_scrape(
            force=True, source=source
        ),
        "telegram.index.recent": lambda self, source: self.enqueue_telegram_recent_index(source),
        "telegram.accesscode.backfill": lambda self, source: (
            self.enqueue_telegram_access_code_backfill(source)
        ),
        "telegram.accesscode.reconcile": lambda self, source: (
            self.enqueue_telegram_access_code_reconcile(source)
        ),
    }

    def enqueue_automation(self, automation_id: str, source: str) -> Dict[str, Any]:
        """调度循环的入口。它按 automation_schedule.id 调用，而那张表里
        只会有目录表中 ``schedulable`` 的那几条。"""
        return self.enqueue_operation(automation_id, source)

    PRUNE_INTERVAL_SECONDS = 300

    def _prune_if_due(self) -> None:
        """空闲时清一次过期作业记录，但不是每秒一次。

        这段挂在 worker 的空闲分支上，而三条 lane 同时空闲是常态——原来等于
        每秒开三个写事务去 DELETE 零行。保留期还能被调到 1 年，那条全表扫描
        只会更贵。三条 lane 共用同一个时间戳，所以五分钟里总共只跑一次。
        """
        now = time.monotonic()
        if now - self._pruned_at < self.PRUNE_INTERVAL_SECONDS:
            return
        self._pruned_at = now
        days = int(self.pipeline.config.jobRetentionDays)
        self.store.prune(days)

    async def _worker(self, lane: Optional[str] = None) -> None:
        while not self.closed:
            job = self.store.acquire_for_lane(lane)
            if not job:
                self._prune_if_due()
                await asyncio.sleep(1)
                continue
            try:
                await self._execute(job)
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(job["id"], "succeeded", "作业执行完成")
            except _CancelledAtCheckpoint:
                continue
            except _JobDeferred:
                continue
            except asyncio.CancelledError:
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(
                        job["id"],
                        "waiting_retry",
                        "服务正在停止，作业稍后继续",
                        next_run_at=iso(utcnow() + timedelta(seconds=5)),
                    )
                raise
            except Exception as exc:
                if self._defer_reconcile_network_error(job, exc):
                    continue
                logger.exception("Unified job %s failed", job["id"])
                self.store.finish(
                    job["id"],
                    "failed",
                    "作业执行失败",
                    failure_code=failure_code_for(exc),
                    # 不是 ``str(exc)``：httpx 的异常文本带整条 URL，而这一行
                    # 会原样出现在作业中心的失败详情里。
                    failure_detail=safe_error_text(exc),
                )

    def _defer_reconcile_network_error(self, job: dict, exc: Exception) -> bool:
        code = failure_code_for(exc)
        if (job['kind'] != 'subscription_reconcile'
                or code not in {'provider_timeout', 'provider_unreachable'}
                or int(job['attempt_count']) >= 3):
            return False
        if self.store.cancelled(job['id']):
            self.store.finish(job['id'], 'cancelled', '已取消订阅核对')
            return True
        delay = 60 * 2 ** max(0, int(job['attempt_count']) - 1)
        self.store.finish(job['id'], 'waiting_retry', '外部服务暂时无法连接，稍后继续核对',
                          failure_code=code, failure_detail=safe_error_text(exc),
                          next_run_at=iso(utcnow() + timedelta(seconds=delay)))
        logger.warning('订阅核对暂时无法连接外部服务，%s 秒后继续：%s', delay, code)
        return True

    def retry_video_size(self, job_id: str) -> dict:
        job = self.store.get(job_id)
        if job['kind'] == 'strm_video_size_maintain':
            return self.video_size_maintenance.retry(job_id)
        if job['kind'] == 'strm_video_sizes':
            return self.video_sizes.retry(job_id)
        raise ValueError('不是可重试的视频大小任务')

    async def _execute(self, job: Dict[str, Any]) -> None:
        handlers = {
            "runtime_maintenance": self._runtime_maintenance,
            "resource_reparse": self._resource_reparse,
            "asset_root_register": self.asset_catalog.register,
            "asset_inventory_scan": self.asset_catalog.scan,
            "strm_video_sizes": self.video_sizes.execute,
            "strm_video_size_maintain": self.video_size_maintenance.execute,
            "presentation_observe": self.presentation.execute,
            "subscription_reconcile": self._reconcile,
            "subscription_restart": self._restart_subscription,
            "resource_prewarm": self._prewarm,
            "subscription_resource_refresh": self._resource_refresh,
            "pansou_search": self._pansou_search,
            "telegram_sync": self._telegram_sync,
            "telegram_recent_index": self._telegram_recent_index,
            "telegram_access_code_backfill": self._telegram_access_code_backfill,
            "telegram_access_code_reconcile": self._telegram_access_code_reconcile,
            "telegram_index_clear": self._index_clear,
            "batch_retry": self._batch_retry,
            "strm_rebuild": self._strm_rebuild,
            "strm_generate": self._strm_generate,
            "metadata_scrape": self._metadata_scrape,
            "temp_organize": self._temp_organize,
            "temp_import_preview": self._temp_import_preview,
            "temp_import_apply": self._temp_import_apply,
            "temp_import_run": self.temp_import_run.execute,
            "series_status": self._series_status,
            "resource_link_check": self._resource_link_check,
            "resource_permanent_recheck": self._resource_permanent_recheck,
            "share_cherry_pick": self._share_cherry_pick,
            "season_alias_probe": self._season_alias_probe,
            "episode_metadata_sync": self._episode_metadata_sync,
            "episode_source_projection": self._episode_source_projection,
        }
        handler = handlers.get(job["kind"])
        if not handler:
            raise RuntimeError("不支持的作业类型")
        # Subscription restart also performs a PanSou refresh. Keep all
        # PanSou callers behind one process-level lock even though they live
        # in different logical queues.
        pansou_kinds = {
            "resource_prewarm",
            "subscription_resource_refresh",
            "pansou_search",
            "resource_link_check",
            "resource_permanent_recheck",
            "subscription_restart",
        }
        # 计时分两层：外层是这类作业端到端花了多久，内层单独把等进程级锁
        # 的时间摘出来。两者差得远就说明慢在跨 lane 抢锁，而不是作业本身。
        async with aspan(f"job.{job['kind']}"):
            if job["kind"] in pansou_kinds:
                async with aspan("lock.pansou"):
                    await self._pansou_lock.acquire()
                try:
                    await handler(job)
                finally:
                    self._pansou_lock.release()
            elif job["kind"] in {
                "telegram_sync",
                "telegram_recent_index",
                "telegram_access_code_backfill",
                "telegram_access_code_reconcile",
                "telegram_index_clear",
            }:
                async with aspan("lock.telegram"):
                    await self._telegram_lock.acquire()
                try:
                    await handler(job)
                finally:
                    self._telegram_lock.release()
            else:
                await handler(job)

    async def _telegram_recent_index(self, job: Dict[str, Any]) -> None:
        return await self.telegram_jobs.telegram_recent_index(job)

    async def _telegram_access_code_backfill(self, job: Dict[str, Any]) -> None:
        return await self.telegram_jobs.telegram_access_code_backfill(job)

    async def _telegram_access_code_reconcile(self, job: Dict[str, Any]) -> None:
        return await self.telegram_jobs.telegram_access_code_reconcile(job)

    async def _pansou_search(self, job: Dict[str, Any]) -> None:
        return await self.resources_jobs.pansou_search(job)

    async def _reconcile(self, job: Dict[str, Any]) -> None:
        return await self.subscriptions_jobs.reconcile(job)

    async def _restart_subscription(self, job: Dict[str, Any]) -> None:
        return await self.subscriptions_jobs.restart_subscription(job)

    async def _reconcile_subscription(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> str:
        return await self.subscriptions_jobs.reconcile_subscription(job, subscription, force=force)

    async def _prewarm(self, job: Dict[str, Any]) -> None:
        return await self.subscriptions_jobs.prewarm(job)

    async def _run_prewarm(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool,
        reason: str,
    ) -> None:
        return await self.subscriptions_jobs.run_prewarm(
            job, subscription, force=force, reason=reason
        )

    async def _resource_refresh(self, job: Dict[str, Any]) -> None:
        return await self.resources_jobs.resource_refresh(job)

    @staticmethod
    def _query_retry_after(expires_at: Optional[str]) -> Optional[int]:
        return ResourceJobs.query_retry_after(expires_at)

    async def _telegram_sync(self, job: Dict[str, Any]) -> None:
        return await self.telegram_jobs.telegram_sync(job)

    def _guard_telegram_attempts(self, child: str, row: Dict[str, Any]) -> None:
        return self.telegram_jobs.guard_telegram_attempts(child, row)

    @staticmethod
    def _stalled_seconds(row: Dict[str, Any]) -> float:
        return TelegramJobs.stalled_seconds(row)

    async def _index_clear(self, job: Dict[str, Any]) -> None:
        return await self.telegram_jobs.index_clear(job)

    async def _batch_retry(self, job: Dict[str, Any]) -> None:
        return await self.strm_jobs.batch_retry(job)

    async def _strm_rebuild(self, job: Dict[str, Any]) -> None:
        return await self.strm_jobs.strm_rebuild(job)

    async def _strm_generate(self, job: Dict[str, Any]) -> None:
        return await self.strm_jobs.strm_generate(job)

    def _scrape_targets(self, root: Path) -> List[Dict[str, Any]]:
        return self.metadata_jobs.scrape_targets(root)

    # A temp root deep or wide beyond this is not the directory this sweep was
    # written for; stopping is safer than deleting on a half-read picture.
    TEMP_CLEANUP_MAX_DIRECTORIES = 200
    TEMP_CLEANUP_MAX_DEPTH = 6

    # 整理只搬视频，字幕从来是留在原地的；删掉就再也配不回去，所以杂项清理绕
    # 开这几个后缀，改成留下并写进报告。
    TEMP_SIDECAR_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"})
    # 115 的写请求最少隔 3 秒，200 次就是十分钟。到顶就收工并说清楚没走完，下一
    # 轮接着来——把整个临时目录一次做完，不值得占住 system lane 半小时。
    TEMP_ORGANIZE_MAX_WRITES = 200
    # 报告里逐个列出的文件数上限：看得见几个例子就够判断该怎么处置，全列出来
    # 只会把摘要淹掉。
    TEMP_ORGANIZE_REPORT_LIMIT = 20
    _SEASON_DIR_RE = re.compile(r"^season\s*0*(\d{1,3})$", re.I)

    def _temp_reserved(self) -> Tuple[List[str], Set[str]]:
        return self.temp_organize_jobs.temp_reserved()

    def _temp_claim(
        self, name: str, subscriptions: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        return self.temp_organize_jobs.temp_claim(name, subscriptions)

    def _temp_repoint_tasks(
        self,
        tmdb_id: int,
        removed: Sequence[str],
        winner_path: str,
        winner_file_id: Optional[str],
        winner_pickcode: Optional[str],
        detail: str,
        *,
        dry_run: bool = False,
    ) -> int:
        return self.temp_organize_jobs.temp_repoint_tasks(
            tmdb_id, removed, winner_path, winner_file_id, winner_pickcode, detail, dry_run=dry_run
        )

    async def _temp_organize(self, job: Dict[str, Any]) -> None:
        return await self.temp_organize_jobs.temp_organize(job)

    def _temp_episode_space(
        self, subscriptions: Sequence[Dict[str, Any]]
    ) -> Tuple[Dict[int, Set[int]], Dict[int, int]]:
        return self.temp_organize_jobs.temp_episode_space(subscriptions)

    async def _temp_sweep(
        self, job: Dict[str, Any], client: Any, root: str, root_id: str
    ) -> Tuple[int, int]:
        return await self.temp_organize_jobs.temp_sweep(job, client, root, root_id)

    # 一天问一次够了：一部剧从连载变完结不是分钟级的事。留 12 小时而不是 24，
    # 是为了让一次手动同步能在当天第二次真的问到 TMDB，而不是空跑一轮。
    SERIES_STATUS_MAX_AGE = timedelta(hours=12)

    async def _series_status(self, job: Dict[str, Any]) -> None:
        return await self.metadata_jobs.series_status(job)

    async def _metadata_scrape(self, job: Dict[str, Any]) -> None:
        return await self.metadata_jobs.metadata_scrape(job)

    async def _refresh_after_scrape(
        self,
        changed: Sequence[Dict[str, Any]] = (),
        handled: Sequence[Dict[str, Any]] = (),
        *,
        force: bool = False,
    ) -> None:
        return await self.metadata_jobs.refresh_after_scrape(changed, handled, force=force)

    async def _share_cherry_pick(self, job: Dict[str, Any]) -> None:
        return await self.resources_jobs.share_cherry_pick(job)

    async def _resource_link_check(self, job: Dict[str, Any]) -> None:
        return await self.resources_jobs.resource_link_check(job)

    _MAX_SIBLINGS = 8

    async def _discover_tmdb_siblings(
        self, job: Dict[str, Any], subscription: Dict[str, Any], tmdb_id: int
    ) -> int:
        return await self.aliases_jobs.discover_tmdb_siblings(job, subscription, tmdb_id)

    async def _fill_sibling_seasons(self, job: Dict[str, Any], tmdb_id: int) -> None:
        return await self.aliases_jobs.fill_sibling_seasons(job, tmdb_id)

    async def _sibling_candidates(
        self, job: Dict[str, Any], tmdb_id: int, air_dates: Dict[Tuple[int, int], str]
    ) -> List[AliasCandidate]:
        return await self.aliases_jobs.sibling_candidates(job, tmdb_id, air_dates)

    def _alias_took_effect(self, subscription: Dict[str, Any]) -> Tuple[int, int]:
        return self.aliases_jobs.alias_took_effect(subscription)

    async def _episode_metadata_sync(self, job: dict) -> None:
        return await self.episode_identity_jobs.execute(job)

    async def _episode_source_projection(self,job: dict) -> None:
        return await self.episode_identity_jobs.project_sources(job)

    async def _season_alias_probe(self, job: Dict[str, Any]) -> None:
        return await self.aliases_jobs.season_alias_probe(job)

    def _alias_group(
        self,
        tmdb_id: int,
        rules: AliasRuleStore,
        groups: List[Dict[str, Any]],
        seasons: List[int],
        evidence: Dict[int, List[Dict[str, Any]]],
        air_dates: Dict[Tuple[int, int], str],
        manual: bool,
    ) -> Tuple[Optional[Dict[str, Any]], str, str]:
        return self.aliases_jobs.alias_group(
            tmdb_id, rules, groups, seasons, evidence, air_dates, manual
        )

    async def _all_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        return await self.aliases_jobs.all_episodes(tmdb_id)

    async def _map_from_sibling(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        tmdb_id: int,
        sibling_tmdb_id: int,
    ) -> None:
        return await self.aliases_jobs.map_from_sibling(job, subscription, tmdb_id, sibling_tmdb_id)

    async def _resource_permanent_recheck(self, job: Dict[str, Any]) -> None:
        return await self.resources_jobs.resource_permanent_recheck(job)

    def _record_resource_refresh(self, subscription_id: str, **values: Any) -> None:
        return self.resources_jobs.record_resource_refresh(subscription_id, **values)

    def _defer_pansou(self, job: Dict[str, Any], exc: PansouSearchError) -> None:
        return self.resources_jobs.defer_pansou(job, exc)

    def _checkpoint(self, job_id: str) -> None:
        if self.store.cancelled(job_id):
            self.store.finish(job_id, "cancelled", "作业已在安全检查点停止")
            raise _CancelledAtCheckpoint()

    def _recent_resource_jobs(self, since: Optional[str]) -> List[str]:
        if since:
            rows = self.conn.execute(
                "SELECT id FROM resource_fetch_job WHERE created_at >= ?",
                (since,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT id FROM resource_fetch_job").fetchall()
        return [row["id"] for row in rows]

    @staticmethod
    def _public(result: Dict[str, Any]) -> Dict[str, Any]:
        job = result["job"]
        return {
            "jobId": job["id"],
            "state": job["state"],
            "deduplicated": result["deduplicated"],
        }

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.retry_after import not_before
from app.application.transfer_recovery import CompletedTransferRecovery

from app.application.asset_delivery import AssetDeliveryError
from app.contracts.episode_identity import EpisodeIdentityError
from app.application.pipeline_delivery_context import (
    DeliveryContextError,
    FrozenDeliveryContext,
    capture_delivery_context,
    validate_delivery_context,
)
from app.domain import (
    TaskState,
)
from app.api_utils import TMDB_POSTER_BASE_URL, tmdb_poster_path
from app.config import AppConfig, AppPaths, CredentialStore, env_setting
from app.db import SubscriptionRepo, CloudDriveRepo
from app.services.tmdb import TMDBClient
from app.services.notify import NoticeRetry, NoticeUnconfirmed, NotifyRouter
from app.services.telegram_source import TelegramSourceService
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.profiling import aspan
from app.resource_catalog import ResourceCatalog
from app.security import redact_sensitive
from app.services.notify import format_ingest_batch
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.library_inventory import LibraryInventory
from app.services.link_health import LinkHealthService
from app.services.organizer import (
    AutoOrganizer,
)
from app.services.pan115 import (
    Pan115Client,
    Pan115DirectoryError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115PermanentError,
    Pan115TransientError,
    safe_error_text,
)
from app.services.pipeline_transfer import TransferStage
from app.services.season_alias import (
    SeasonAliasStore,
)
from app.services.transfer_dependencies import TransferDependencies
from app.services.pipeline_search import NO_LOCAL_RESOURCE, SearchDependencies, SearchStage
from app.services.pipeline_organize import OrganizeDependencies, OrganizeStage
from app.services.pipeline_delivery import DeliveryDependencies, DeliveryStage
from app.services.pipeline_season import ShareSeasonVerifier
from app.services.pipeline_matching import (
    PipelineFileMatcher,
    file_sizes,
    subscription_titles,
)


from app.services.pipeline_capabilities import PipelineJobs
from app.services.pipeline_subscriptions import SubscriptionReconciliation
from app.services.pipeline_resources import ResourceSupply
from app.services.pipeline_manual import ManualPacks
from app.services.pipeline_intake import MessageIntake

logger = logging.getLogger("pipeline")


class PipelineEngine:
    """Single-process persistent ingestion worker with restart-safe stage boundaries."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        subscription_repo: SubscriptionRepo,
        drive_repo: CloudDriveRepo,
        config: AppConfig,
        tmdb_client: Optional[TMDBClient],
        notify_router: NotifyRouter,
    ):
        self.conn = conn
        self.subscription_repo = subscription_repo
        self.drive_repo = drive_repo
        self.config = config
        self.tmdb = tmdb_client
        self.notify = notify_router
        from app.services.episode_identity.task_creation import initialize_task_identity
        self.snapshots = LibraryInventory(conn, lambda: self.config)
        self.store = PipelineStore(conn, delivery_context_factory=self._capture_delivery_context,
            identity_initializer=lambda identifier,context:initialize_task_identity(self.conn, identifier, context, self.snapshots))
        self.resources = ResourceCatalog(conn)
        self.season_aliases = SeasonAliasStore(conn)
        self.organizer = AutoOrganizer()
        self.worker_task: Optional[asyncio.Task] = None
        self.closed = False
        self.delivery_maintenance_hold = env_setting("ASSET_DELIVERY_HOLD").lower() in {"true", "1"}
        # 同 JobCenter._pruned_at：monotonic() 是开机以来的秒数，0.0 在
        # 刚开机的机器上会被误读成「刚清理过」。
        self._pruned_events_at: float = float("-inf")
        self._pruned_caches_at: float = float("-inf")
        self.telegram_source: Optional[TelegramSourceService] = None
        self.job_center: Optional[PipelineJobs] = None
        self.reconciliation = SubscriptionReconciliation(
            conn,
            self.store,
            self.snapshots,
            subscription_repo,
            lambda: self.tmdb,
            lambda: self.search,
        )
        self.resource_supply = ResourceSupply(
            conn,
            self.store,
            self.resources,
            subscription_repo,
            lambda: self.config,
            lambda: self._pansou(),
            lambda: self.job_center,
            self.refresh_awaiting_selection_candidates,
            lambda: self.search,
        )
        self.manual_packs = ManualPacks(
            self.store,
            self.snapshots,
            self._subscription,
            self._asset_delivery_context,
            self._drive,
            self._transfer_target_dir,
        )
        self.message_intake = MessageIntake(
            conn,
            self.store,
            self._subscription,
            self.manual_movie_gap,
            self.manual_pack_gaps,
            lambda: self.job_center,
        )

    @property
    def _last_pansou_fetch_at(self) -> Optional[datetime]:
        return self.resource_supply._last_pansou_fetch_at

    @_last_pansou_fetch_at.setter
    def _last_pansou_fetch_at(self, value: Optional[datetime]) -> None:
        self.resource_supply._last_pansou_fetch_at = value

    def reload(self, config: AppConfig, tmdb_client: Optional[TMDBClient]) -> None:
        self.config = config
        self.tmdb = tmdb_client

    def _capture_delivery_context(
        self, subscription: dict, season: int, episode: int
    ) -> FrozenDeliveryContext:
        if self.delivery_maintenance_hold:
            raise DeliveryContextError("delivery_maintenance_hold")
        context = capture_delivery_context(
            self.conn,
            self.config,
            self.drive_repo.fetch_all(),
            {**subscription, "category": self._category(subscription)},
            season,
            episode,
            signing_key_path=AppPaths.STRM_KEY,
        )
        if context is None:
            raise DeliveryContextError("inventory_delivery_scope_not_ready")
        return context

    def _asset_delivery_context(self, task: dict) -> FrozenDeliveryContext:
        context = validate_delivery_context(
            self.conn,
            self.config,
            self.drive_repo.fetch_all(),
            task,
            signing_key_path=AppPaths.STRM_KEY,
        )
        if context is None:
            raise DeliveryContextError("delivery_policy_retired")
        return context

    def retry_task(self, task_id: str) -> dict:
        from app.contracts.task_status import requires_episode_source_review

        task = self.store.get_task(task_id)
        if task.get("completion_policy") != "asset_delivery_v1":
            raise ValueError("历史任务仅供查阅，请通过当前订阅创建任务")
        from app.application.held_transfer import held_file_review
        if held_file_review(task):
            raise ValueError("旧任务的目录绑定已变，请先核对原转存")
        reason = task.get("delivery_hold_reason")
        if self.delivery_maintenance_hold:
            raise ValueError("新交付流程维护中，恢复兼容版本后才能继续")
        if not reason:
            if task.get("failure_code")=="original_transfer_failed":
                raise ValueError("115 已确认原请求失败，请核对原接收记录")
            if requires_episode_source_review(task):
                raise ValueError("请在本集的「指认文件」中核对原转存或换源补集")
            original = self.conn.execute("""SELECT t.id FROM episode_cutover_owner o
                JOIN transfer_job t ON t.id=o.transfer_id WHERE o.task_id=?""", (task_id,)).fetchall()
            if original and task['state'] in ('failed', 'pending_transfer', 'transferring'):
                if len(original) != 1 or task['transfer_job_id'] != original[0][0]:
                    raise DeliveryContextError("identity_original_transfer_review")
                self._asset_delivery_context(task)
                return self.store.set_fields(task_id, state="transferring", next_run_at=iso(), lease_until=None)
            return self.store.retry(task_id)
        from app.services.episode_identity.cutover import resolve_review
        from app.repositories import write_transaction
        with write_transaction(self.conn):
            resolve_review(self.conn, task_id, self._capture_delivery_context)
            self._asset_delivery_context(self.store.get_task(task_id))
        return self.store.release_delivery_hold(task_id, reason)

    def start(self) -> None:
        if self.worker_task and not self.worker_task.done():
            return
        cleanup = self.store.sanitize_candidates()
        if cleanup["deleted"] or cleanup["requeued"]:
            logger.warning(
                "Removed %s irrelevant candidates and requeued %s tasks",
                cleanup["deleted"],
                cleanup["requeued"],
            )
        recovered = self.store.recover_expired_leases()
        if recovered:
            logger.info("Recovered %s tasks interrupted by the previous worker", recovered)
        self.closed = False
        self.worker_task = asyncio.create_task(self._worker_loop(), name="pipeline-worker")

    async def stop(self) -> None:
        self.closed = True
        for task in (self.worker_task,):
            if task:
                task.cancel()
        for task in (self.worker_task,):
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self.worker_task = None

    # 循环本身出错（多半是 ``database is locked``）之后等多久再转下一圈。
    WORKER_FAULT_BACKOFF_SECONDS = 5.0

    async def _worker_loop(self) -> None:
        """一直转到 ``stop()``；任何一圈出的错都不许把循环本身带走。
        """
        while not self.closed:
            try:
                await self._worker_step()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Pipeline worker loop fault; continuing")
                await asyncio.sleep(self.WORKER_FAULT_BACKOFF_SECONDS)

    @property
    def manual_wash_worker_ready(self) -> bool:
        from app.application.manual_wash_dispatch import available
        return available(self.conn)

    async def _worker_step(self) -> None:
        task = self.store.acquire_next(lease_seconds=180)
        if not task:
            from app.application.replacement import step
            from app.application import recycling, upgrade_acquisition, manual_wash_dispatch, manual_wash_acquisition
            # One worker lanes both the group acquisition and exact member
            # switches; both independently require the dormant feature gate.
            if await manual_wash_dispatch.step(self) or await manual_wash_acquisition.step(self):
                return
            if (await step(self) or await recycling.step(self) or await upgrade_acquisition.step(self)
                    or await upgrade_acquisition.step_automatic(self)):
                return
            await asyncio.sleep(1)
            return
        try:
            await self.process(task)
        except Pan115CircuitOpenError as exc:
            current = self.store.get_task(task["id"])
            resume = self._resume_state(current["state"])
            if current["state"] == resume.value:
                self.store.release(task["id"], not_before(utcnow(), exc.retry_after))
            else:
                self.store.transition(
                    task["id"],
                    resume,
                    "risk_control",
                    f"115 风控保护暂停任务，将在 {exc.retry_after} 秒后继续",
                    next_run_at=not_before(utcnow(), exc.retry_after),
                )
        except Pan115CredentialError as exc:
            self.store.fail(
                task["id"],
                "transfer",
                "credential_invalid",
                str(exc),
                True,
                self._resume_state(task["state"]),
            )
        except asyncio.CancelledError:
            try:
                self.store.release(task["id"], utcnow())
            except Exception:
                logger.exception("Could not release cancelled pipeline task %s", task["id"])
            raise
        except Exception as exc:
            self._persist_task_failure(task, exc)

    def _persist_task_failure(self, task: Dict[str, Any], exc: Exception) -> None:
        """把一次执行失败记到这条任务头上。

        整理阶段会一次认领一批同目标目录的任务，其中一条出错不该拖垮整批，
        也不该记到 worker 当时拿在手里的那条上——所以这段从 worker 循环里
        拆出来，按任务 id 复用。

        异常文本原样进任务时间线，再经接口和通知出去，所以这里统一脱敏：
        第三方库的报错里夹着整条带 query 的 URL 并不少见。
        """
        logger.exception("Pipeline task %s failed at state %s", task["id"], task["state"])
        try:
            current = self.store.get_task(task["id"])
            if isinstance(exc, DeliveryContextError):
                self.store.hold_delivery_task(task["id"], exc.code)
            elif isinstance(exc, EpisodeIdentityError):
                self.store.hold_delivery_task(task['id'],str(exc))
            elif isinstance(exc, (ValueError, FileExistsError, KeyError)):
                self.store.fail(
                    task["id"],
                    self._stage(current["state"]),
                    "non_retryable_error",
                    redact_sensitive(str(exc)),
                    False,
                    self._resume_state(current["state"]),
                )
            elif isinstance(exc, Pan115PermanentError):
                # 115 已经把话说死了：同一个请求再发一次还是同一个回答。排一轮
                # 5/15/60 分钟的自动重试只是把那句话推迟一小时再听一遍，中间
                # 这条任务一直占着位子。直接落 failed，但 retryable 留着——换源
                # 或者改完配置之后，手动重试这条路仍然是通的。
                self.store.fail(
                    task["id"],
                    self._stage(current["state"]),
                    exc.code,
                    safe_error_text(exc),
                    True,
                    self._resume_state(current["state"]),
                )
            elif isinstance(exc, Pan115TransientError):
                self._schedule_business_retry(
                    current,
                    safe_error_text(exc),
                    "provider_unavailable",
                )
            elif isinstance(exc, Pan115DirectoryError):
                self._schedule_business_retry(current, redact_sensitive(str(exc)), exc.code)
            else:
                self._schedule_business_retry(current, redact_sensitive(str(exc)))
        except Exception:
            logger.exception("Could not persist failure for task %s", task["id"])

    EVENT_PRUNE_INTERVAL_SECONDS = 300

    async def _flush_ingest_notices(self) -> None:
        """把安静下来的入库批次各发一条 Telegram 通知。

        按作品合并已完成的交付事实。批次保存在数据库，服务重启后继续发送。
        """

        try:
            batches = self.store.ingest_notices_due()
        except Exception:
            logger.exception("待播报的入库批次读取失败")
            return
        for rows in batches:
            subscription_id = rows[0]["subscription_id"]
            ids = [row["id"] for row in rows]
            try:
                if self.config.enableTgNotify:
                    message = format_ingest_batch(rows)
                    poster = self._ingest_poster(subscription_id)
                    self.store.claim_ingest_notice(ids)
                    await self.notify.send(
                        message, photo=poster,
                    )
                # 开关关着也要标。不标的话，哪天打开就会把积压的历史当成新
                # 消息一次全推出来。
                self.store.mark_ingest_notified(ids)
            except NoticeRetry as exc:
                self.store.defer_ingest_notice(ids, exc.seconds)
                logger.warning("Telegram 通知将在 %s 秒后重试", exc.seconds)
                return
            except NoticeUnconfirmed as exc:
                logger.warning("Telegram 未确认送达，已暂停重复发送：订阅 %s", subscription_id)
                if exc.retry_after:
                    # Protect later sends without releasing this batch's claim.
                    self.store.defer_ingest_notice([], exc.retry_after)
                    return
            except Exception:
                logger.exception("入库通知处理失败：订阅 %s", subscription_id)

    def _ingest_poster(self, subscription_id: str) -> Optional[str]:
        """通知配图的地址，没有就 None。

        只认 TMDB 的图：取图的是 Telegram 的服务器，不是浏览器。
        ``public_poster_url`` 同时放行自家的 ``/api/v1/library/poster/``，那条
        路径只在本机可达，发过去只会让 Telegram 回 400。
        """

        try:
            subscription = self._subscription(subscription_id)
        except KeyError:
            return None
        poster = tmdb_poster_path(subscription.get("poster_path"))
        return f"{TMDB_POSTER_BASE_URL}{poster}" if poster else None

    def _prune_task_events_if_due(self) -> None:
        """调度循环每 30 秒转一圈，但这一条不必跟着转。

        它是三条清理里最贵的——要拿 pipeline_event 去连 pipeline_task 筛已终结
        的任务。而且默认是「永久保留」，那种情况下连库都不碰。
        """
        now = time.monotonic()
        if now - self._pruned_events_at < self.EVENT_PRUNE_INTERVAL_SECONDS:
            return
        self._pruned_events_at = now
        self.store.prune_task_events(int(getattr(self.config, "taskEventRetentionDays", 0)))

    def _prune_caches_if_due(self) -> None:
        """链接体检和资源缓存的过期清理，跟事件清理一个节奏。

        两条删的都是 30 天前的行，30 秒跑一次和 5 分钟跑一次删掉的是同一批。
        差别只在写事务：生产上这两张表分别只有几十行，常年 0 命中，却每 30 秒
        往一个单写者的 SQLite 上压两个空事务。
        """
        now = time.monotonic()
        if now - self._pruned_caches_at < self.EVENT_PRUNE_INTERVAL_SECONDS:
            return
        self._pruned_caches_at = now
        self.store.prune_link_health()
        self.resources.prune()

    def _pansou(self) -> Optional[PansouSearchEngine]:
        if not self.config.pansouAPIAddress:
            return None
        return PansouSearchEngine(
            self.config.pansouAPIAddress,
            self.config.httpProxy,
            CredentialStore.get("pansou.api_token"),
        )

    async def _refresh_pansou_health_if_due(self, now: datetime, force: bool = False) -> None:
        previous = self.store.pansou_runtime()
        last = parse_iso(previous.get("last_checked_at"))
        if not force and last and now - last < timedelta(minutes=5):
            return
        engine = self._pansou()
        if not engine:
            self.store.save_pansou_runtime(
                healthy=0, last_checked_at=iso(now), error_code="not_configured"
            )
            return
        try:
            data = await engine.health()
            self.store.save_pansou_runtime(
                healthy=bool(data.get("status") == "ok" or data.get("healthy", False)),
                auth_enabled=bool(data.get("auth_enabled", data.get("authEnabled", False))),
                channel_count=int(data.get("channels_count", data.get("channelCount", 0)) or 0),
                plugin_count=int(data.get("plugin_count", data.get("pluginCount", 0)) or 0),
                last_checked_at=iso(now),
                error_code=None,
            )
        except PansouSearchError:
            self.store.save_pansou_runtime(
                healthy=0, last_checked_at=iso(now), error_code="unavailable"
            )

    async def process(self, task: Dict[str, Any]) -> None:
        task = self.store.get_task(task["id"])
        if str(task.get("completion_policy") or "").startswith("legacy_"):
            return
        if task.get("delivery_hold_reason"):
            return
        if self.delivery_maintenance_hold:
            self.store.hold_delivery_task(task["id"], "delivery_maintenance_hold")
            return
        state = TaskState(task["state"])
        from app.services.episode_eligibility import EpisodeEligibility
        if not EpisodeEligibility(self.conn).allow(task, owned=True):
            return
        self._asset_delivery_context(task)
        # 按进入时的状态计时，不是按推进后的状态：这里量的是「从这个状态
        # 往前走一步要多久」，一部剧集会在各状态上分别累计。
        async with aspan(f"pipeline.{state.value}"):
            if state == TaskState.PENDING_SEARCH:
                await self._search(task)
            elif state == TaskState.PENDING_TRANSFER:
                await self._submit_transfer(task)
            elif state == TaskState.TRANSFERRING:
                await self._confirm_transfer(task)
            elif state == TaskState.PENDING_ORGANIZE:
                await self._organize(task)
            elif state == TaskState.PENDING_STRM:
                await self._generate_strm(task)
            elif state == TaskState.PENDING_DELIVERY:
                await self._deliver_asset(task)
            elif state == TaskState.AWAITING_DELIVERY:
                raise AssetDeliveryError("delivery_receipt_missing")
            else:
                self.store.release(task["id"])

    async def reconcile_all(self) -> Dict[str, int]:
        return await self.reconciliation.reconcile_all()

    def prewarm_allowed(self, reason: str) -> bool:
        return self.resource_supply.prewarm_allowed(reason)

    def prewarm_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
        priority: int = 60,
        reason: str = "subscription",
        max_jobs: int = 4,
        force: bool = False,
        fetch_ids: list[str] | None = None,
    ) -> int:
        return self.resource_supply.prewarm_subscription(
            subscription,
            season=season,
            priority=priority,
            reason=reason,
            max_jobs=max_jobs,
            force=force,
            fetch_ids=fetch_ids,
        )

    def resource_prewarm_queries(
        self, subscription: Dict[str, Any], *, season: Optional[int] = None, force: bool = False
    ) -> List[Dict[str, Any]]:
        return self.resource_supply.resource_prewarm_queries(
            subscription, season=season, force=force
        )

    def resource_refresh_eligibility(
        self, subscription: Dict[str, Any], *, season: Optional[int] = None
    ) -> Dict[str, Any]:
        return self.resource_supply.resource_refresh_eligibility(subscription, season=season)

    def resource_refresh_candidates(self, *, ignore_timing: bool = False) -> List[Dict[str, Any]]:
        return self.resource_supply.resource_refresh_candidates(ignore_timing=ignore_timing)

    def resource_refresh_state(self, subscription_id: str) -> Dict[str, Any]:
        return self.resource_supply.resource_refresh_state(subscription_id)

    def record_resource_refresh(
        self,
        subscription_id: str,
        *,
        result: Optional[str] = None,
        skip_reason: Optional[str] = None,
        next_eligible_at: Optional[datetime] = None,
        job_id: Optional[str] = None,
        error_code: Optional[str] = None,
        clear_error: bool = False,
        evaluated: bool = False,
        started: bool = False,
        completed: bool = False,
    ) -> None:
        return self.resource_supply.record_resource_refresh(
            subscription_id,
            result=result,
            skip_reason=skip_reason,
            next_eligible_at=next_eligible_at,
            job_id=job_id,
            error_code=error_code,
            clear_error=clear_error,
            evaluated=evaluated,
            started=started,
            completed=completed,
        )

    def resource_refresh_overview(self) -> Dict[str, Any]:
        return self.resource_supply.resource_refresh_overview()

    async def _process_resource_fetch(self) -> None:
        return await self.resource_supply._process_resource_fetch()

    def classify_collected_resources(self, query: Optional[str] = None) -> Dict[str, int]:
        return self.resource_supply.classify_collected_resources(query)

    def _classify_collected_resources(self, query: Optional[str] = None) -> Dict[str, int]:
        return self.resource_supply._classify_collected_resources(query)


    def subscription_settled(self, subscription: Dict[str, Any]) -> bool:
        return self.reconciliation.subscription_settled(subscription)

    async def reconcile_subscription(
        self, subscription: Dict[str, Any], *, force: bool = False
    ) -> Dict[str, Any]:
        return await self.reconciliation.reconcile_subscription(subscription, force=force)

    # 「资源库里没有」这句话，一条任务只说一次。等一部周更番的下一集可以等上
    # 几十天，期间每隔几分钟就被唤醒重查一遍——结论一次没变过。
    _NO_LOCAL_RESOURCE = NO_LOCAL_RESOURCE

    def _waiting_resource_detail(self, subscription: Dict[str, Any]) -> str:
        return self.reconciliation._waiting_resource_detail(subscription)

    @property
    def search(self) -> SearchStage:
        return SearchStage(SearchDependencies(self.store, self.resources, self._subscription))

    async def _search(self, task: Dict[str, Any]) -> None:
        from app.services.episode_eligibility import EpisodeEligibility
        if not EpisodeEligibility(self.conn).allow(self.store.get_task(task["id"]), owned=True):
            return
        await self.search.run(task)

    def _local_catalog_candidates(
        self,
        task: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        classify: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return the current local catalog candidates for one media task.

        This deliberately has no provider I/O.  Keeping it shared by the
        worker and the manual refresh command prevents an old candidate
        snapshot from hiding resources collected or classified later.
        """

        return self._catalog_candidates_and_dead_links(
            task,
            subscription,
            classify=classify,
        )[0]

    def _catalog_candidates_and_dead_links(
        self,
        task: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        classify: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        return self.search.eligible_candidates(task, subscription, classify=classify)

    def refresh_task_candidates(self, task_id: str) -> Dict[str, Any]:
        """Refresh one manual-selection snapshot from the local resource catalog.

        The command is intentionally restricted to the two pre-transfer manual
        states.  It never enqueues PanSou, Telegram, link-check, or 115 work.
        """

        task = self.store.get_task(task_id)
        from app.services.episode_eligibility import EpisodeEligibility
        if task["media_kind"] == "tv":
            from app.contracts.episode_identity import EpisodeIdentityError
            from app.services.episode_identity.candidates import candidate_context
            try:
                candidate_context(task)
            except EpisodeIdentityError:
                raise ValueError("任务记录不完整，无法刷新本地来源") from None
        if not EpisodeEligibility(self.conn).allow(task):
            raise ValueError("尚未到播出日期或日期未知，请先核对排期")
        allowed = {
            TaskState.WAITING_RESOURCE.value,
            TaskState.AWAITING_SELECTION.value,
        }
        if task["state"] not in allowed:
            raise ValueError("当前阶段不能刷新人工候选")
        subscription = self._subscription(task["subscription_id"])
        candidates = self._local_catalog_candidates(task, subscription)
        existing = self.store.candidates(task_id)
        existing_keys = {(item.get("share_hash"), item.get("origin_id")) for item in existing}
        candidate_keys = {(item.get("share_hash"), item.get("origin_id")) for item in candidates}
        # A refresh that comes back empty must not wipe the snapshot the user is
        # looking at.  待选源 exists precisely so a human can pick from
        # something, the state machine has no way back to 等待资源 from there,
        # and an empty chooser is the one outcome the caller cannot act on.
        # Report the miss and leave the existing candidates alone.
        if existing_keys == candidate_keys or not candidates:
            return {
                "task": task,
                "candidateCount": len(existing),
                "catalogMatchCount": len(candidates),
                "changed": False,
            }
        replaced = self.store.replace_candidates(task_id, candidates)
        updated = self.store.transition(
            task_id,
            TaskState.AWAITING_SELECTION,
            "search",
            f"已从本地资源库刷新候选：{len(replaced)} 条；未请求 PanSou、Telegram 或 115",
        )
        return {
            "task": updated,
            "candidateCount": len(replaced),
            "catalogMatchCount": len(candidates),
            "changed": True,
        }

    def refresh_awaiting_selection_candidates(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
    ) -> int:
        """Update stale manual-selection snapshots after local classification.

        A resource can be collected after a task already entered manual
        selection.  Refreshing just those snapshots keeps the chooser aligned
        with the canonical catalog while preserving the manual confirmation
        gate and avoiding every external integration.
        """

        rows = self.conn.execute(
            """SELECT id FROM pipeline_task
               WHERE subscription_id = ? AND state = ?
                 AND (? IS NULL OR season = ?)
               ORDER BY created_at ASC""",
            (
                subscription["id"],
                TaskState.AWAITING_SELECTION.value,
                season,
                season,
            ),
        ).fetchall()
        refreshed = 0
        for row in rows:
            result = self.refresh_task_candidates(row["id"])
            refreshed += int(result["changed"])
        return refreshed

    def _schedule_business_retry(
        self, task: Dict[str, Any], detail: str, error_code: str = "transient_error"
    ) -> None:
        """Retry transient post-search stage failures without busy-looping.

        The 115 client still performs every request through its conservative
        account scheduler. This delay is an additional business-level backoff,
        not a replacement for request throttling or circuit breaking.
        """
        attempts = int(task.get("attempt_count") or 0) + 1
        delays = (300, 900, 3600)
        stage = self._stage(task["state"])
        resume = self._resume_state(task["state"])
        if attempts > len(delays):
            self.store.fail(
                task["id"],
                stage,
                "automatic_retry_exhausted"
                if error_code == "transient_error"
                else f"{error_code}_retry_exhausted",
                f"自动重试已用尽：[{error_code}] {detail}",
                True,
                resume,
            )
            return
        delay = delays[attempts - 1]
        self.store.transition(
            task["id"],
            resume,
            stage,
            f"临时错误，将在 {delay // 60} 分钟后自动重试：[{error_code}] {detail}",
            {"attempt_count": attempts},
            utcnow() + timedelta(seconds=delay),
        )

    @property
    def file_matcher(self) -> PipelineFileMatcher:
        return PipelineFileMatcher(self.conn, self.subscription_repo, self.season_aliases)

    @property
    def transfer(self) -> TransferStage:
        # 不缓存阶段，避免引擎与阶段互相持有；配置仍按需读取。
        matcher = self.file_matcher
        return TransferStage(
            TransferDependencies(
                conn=self.conn,
                store=self.store,
                resources=self.resources,
                get_config=lambda: self.config,
                delivery_context=self._asset_delivery_context,
                require_cloud_path=self._require_cloud_path,
                check_links=self._pansou_check,
                drive=self._drive,
                target_directory=self._transfer_target_dir,
                season_is_guessed=matcher.season_is_guessed,
                check_season=self.season_verifier.verify,
                file_sizes=file_sizes,
                select_file=matcher.select_file,
                observed_wrong_season=matcher.observed_wrong_season,
            )
        )

    async def _submit_transfer(self, task: Dict[str, Any]) -> None:
        from app.services.episode_eligibility import EpisodeEligibility
        if not EpisodeEligibility(self.conn).allow(self.store.get_task(task["id"]), owned=True):
            return
        await self.transfer._submit_transfer(task)
        self.search.requeue_after_rejected_transfer(self.store.get_task(task["id"]))

    async def _confirm_transfer(self, task: Dict[str, Any]) -> None:
        return await self.transfer._confirm_transfer(task)

    async def _pansou_check(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        force: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        return await LinkHealthService(self.store, self._pansou).check_links(
            candidates, force=force
        )

    @property
    def organize(self) -> OrganizeStage:
        return OrganizeStage(
            OrganizeDependencies(
                store=self.store,
                config=self.config,
                organizer=self.organizer,
                delivery_context=self._asset_delivery_context,
                require_cloud_path=self._require_cloud_path,
                drive=self._drive,
                category=self._category,
            )
        )

    async def _organize(self, task: Dict[str, Any]) -> None:
        await self.organize.run(task)

    @property
    def delivery(self) -> DeliveryStage:
        return DeliveryStage(
            DeliveryDependencies(
                conn=self.conn,
                store=self.store,
                config=self.config,
                metadata_enqueue=self.job_center.enqueue_metadata_scrape
                if self.job_center and self.tmdb
                else None,
            )
        )

    async def _generate_strm(self, task: Dict[str, Any]) -> None:
        await self.delivery.generate(task)

    async def _deliver_asset(self, task: Dict[str, Any]) -> None:
        await self.delivery.deliver(task)

    def _require_cloud_path(
        self,
        task: Dict[str, Any],
        field: str,
        stage: str,
        resume_state: TaskState,
    ) -> bool:
        if str(getattr(self.config, field, "") or "").strip():
            return True
        label = "115 临时目录" if field == "tempDir" else "115 媒体目录"
        self.store.fail(
            task["id"],
            stage,
            f"{field}_not_configured",
            f"未选择 {label}，请在系统设置中选择后手动重试",
            True,
            resume_state,
        )
        return False

    @property
    def season_verifier(self) -> ShareSeasonVerifier:
        return ShareSeasonVerifier(self.store, self.resources, self.file_matcher)

    def _subscription(self, subscription_id: str) -> Dict[str, Any]:
        return self.file_matcher.subscription(subscription_id)

    titles = staticmethod(subscription_titles)

    @staticmethod
    def _category(subscription: Dict[str, Any]) -> str:
        category = subscription.get("category")
        if category in {"电影", "剧集", "动漫", "综艺"}:
            return category
        return "电影" if subscription.get("kind") == "movie" else "剧集"

    category = _category

    def _transfer_target_dir(self, task: Dict[str, Any]) -> str:
        return self._asset_delivery_context(task).transfer_target_dir

    def unmatched_transfer_files(self, task_id: str) -> List[Dict[str, Any]]:
        return self.manual_packs.unmatched_transfer_files(task_id)

    @property
    def transfer_recovery(self) -> CompletedTransferRecovery:
        def context(task: dict) -> FrozenDeliveryContext:
            if self.delivery_maintenance_hold:
                raise ValueError("交付维护中，暂不能恢复任务")
            return self._asset_delivery_context(task)

        return CompletedTransferRecovery(self.store, context, self.file_matcher.select_file, self._drive)

    def manual_pack_gaps(self, subscription_id: str) -> List[Dict[str, Any]]:
        return self.manual_packs.manual_pack_gaps(subscription_id)

    def commit_manual_pack(
        self, subscription_id: str, url: str, selections: Sequence[Dict[str, Any]]
    ) -> Dict[str, Any]:
        return self.manual_packs.commit_manual_pack(subscription_id, url, selections)

    def manual_movie_gap(self, subscription_id: str) -> Optional[Dict[str, Any]]:
        return self.manual_packs.manual_movie_gap(subscription_id)

    async def commit_manual_pack_async(self,subscription_id: str,url: str,selections: Sequence[Dict[str,Any]], *,
                                       operation_id: str | None=None) -> dict:
        from app.services.episode_identity.manual_command import commit_identity_pack_async
        return await commit_identity_pack_async(self.conn, self.config, subscription_id, url, selections, AppPaths.STRM_KEY,
                                                operation_id=operation_id)

    def preview_message_links(self, text: str, subscription_ids: Sequence[str]) -> Dict[str, Any]:
        return self.message_intake.preview_message_links(text, subscription_ids)

    async def preview_message_links_async(self,text: str,subscription_ids: Sequence[str], *, torrent_metadata: str | None=None) -> dict:
        from app.application.message_commands import message_work_async
        return await message_work_async(self.conn,text,subscription_ids=subscription_ids,torrent_metadata=torrent_metadata)

    async def commit_message_links_async(self,text: str,selections: Sequence[dict], *, operation_id: str | None=None,
                                         torrent_metadata: str | None=None, registered_archive: bool=False) -> dict:
        from app.application.message_commands import message_work_async
        return await message_work_async(self.conn,text,selections=selections,operation_id=operation_id,torrent_metadata=torrent_metadata,registered_archive=registered_archive)

    def _known_resources(self, urls: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        return self.message_intake._known_resources(urls)

    def _message_link_structure(
        self, text: str, reference: Any, subscriptions: Sequence[Dict[str, Any]]
    ) -> Any:
        return self.message_intake._message_link_structure(text, reference, subscriptions)

    @staticmethod
    def _title_agrees(structure: Any, subscription: Dict[str, Any]) -> bool:
        return MessageIntake._title_agrees(structure, subscription)

    def commit_message_links(
        self, text: str, selections: Sequence[Dict[str, Any]]
    ) -> Dict[str, Any]:
        return self.message_intake.commit_message_links(text, selections)

    def default_drive(self) -> Tuple[Dict[str, Any], Pan115Client]:
        return self._default_drive()

    async def check_links(
        self, candidates: Sequence[Dict[str, Any]], *, force: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        return await self._pansou_check(candidates, force=force)

    async def process_resource_fetch(self) -> None:
        await self._process_resource_fetch()

    def _default_drive(self) -> Tuple[Dict[str, Any], Pan115Client]:
        drives = [item for item in self.drive_repo.fetch_all() if item["kind"] == "pan115"]
        drive = next((item for item in drives if item.get("is_default")), None) or (
            drives[0] if drives else None
        )
        if not drive:
            raise RuntimeError("未配置 115 云盘")
        return drive, Pan115Client(
            drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy, self.conn
        )

    def _drive(self, drive_id: str) -> Tuple[Dict[str, Any], Pan115Client]:
        drive = next((item for item in self.drive_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive or drive["kind"] != "pan115":
            raise RuntimeError("任务绑定的 115 云盘不存在")
        return drive, Pan115Client(
            drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy, self.conn
        )

    def observation_drive(self, drive_id: str) -> Tuple[Dict[str,Any],Pan115Client]:
        # No inventory of accounts/credentials for a read scoped to an exact drive.
        row = self.conn.execute("SELECT id,name FROM cloud_drive_instance WHERE id=? AND kind='pan115'",
                                (drive_id,)).fetchone()
        if not row:
            raise RuntimeError("原请求的云盘不存在")
        config = dict(self.conn.execute(
            "SELECT key,value FROM cloud_drive_config WHERE drive_id=? AND key IN ('cookie','userAgent')",
            (drive_id,)))
        return dict(row), Pan115Client(row["id"],row["name"],config,self.config.httpProxy,self.conn)

    def drive(self,drive_id: str) -> Tuple[Dict[str,Any],Pan115Client]:
        return self._drive(drive_id)

    @staticmethod
    def _stage(state: str) -> str:
        if "search" in state or state == TaskState.AWAITING_SELECTION.value:
            return "search"
        if "transfer" in state:
            return "transfer"
        if "organize" in state or state == TaskState.ORGANIZING.value:
            return "organize"
        if "strm" in state or state == TaskState.GENERATING_STRM.value:
            return "strm"
        return "delivery"

    @staticmethod
    def _resume_state(state: str) -> TaskState:
        mapping = {
            TaskState.PENDING_SEARCH.value: TaskState.PENDING_SEARCH,
            TaskState.SEARCHING.value: TaskState.PENDING_SEARCH,
            TaskState.WAITING_RESOURCE.value: TaskState.PENDING_SEARCH,
            TaskState.PENDING_TRANSFER.value: TaskState.PENDING_TRANSFER,
            TaskState.TRANSFERRING.value: TaskState.TRANSFERRING,
            TaskState.PENDING_ORGANIZE.value: TaskState.PENDING_ORGANIZE,
            TaskState.ORGANIZING.value: TaskState.PENDING_ORGANIZE,
            TaskState.PENDING_STRM.value: TaskState.PENDING_STRM,
            TaskState.GENERATING_STRM.value: TaskState.PENDING_STRM,
            TaskState.PENDING_DELIVERY.value: TaskState.PENDING_DELIVERY,
            TaskState.AWAITING_DELIVERY.value: TaskState.PENDING_DELIVERY,
        }
        return mapping.get(state, TaskState.PENDING_SEARCH)

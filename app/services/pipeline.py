import asyncio
import logging
import time
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from croniter import croniter

from app.domain import (
    CandidateMatcher,
    EpisodeFileMatcher,
    MissingEpisodeCalculator,
    TaskState,
    download_link_size,
    extract_resource_references,
    link_captions,
    normalize_share_url,
    normalize_title,
    observed_season_from_files,
    parse_download_link_structure,
    parse_resource_structure,
    resource_share_hash,
    resource_url_hash,
    resource_url_with_access,
    series_ended,
    transfer_label,
    transfer_type_for_url,
)
from app.api_utils import TMDB_POSTER_BASE_URL, tmdb_poster_path
from app.config import CredentialStore
from app.pipeline_store import PipelineStore, SnapshotStore, iso, parse_iso, utcnow
from app.profiling import aspan, span
from app.resource_catalog import ResourceCatalog
from app.services.notify import format_ingest_batch, season_line
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.library_sync import EmbyLibrarySyncService
from app.services.organizer import (
    AutoOrganizer,
    MediaNaming,
    VIDEO_EXTENSIONS,
    decision_lines,
    identity_title,
)
from app.services.pan115 import (
    CloudFile, Pan115AccessCodeError, Pan115Client, Pan115ShareInvalidError,
    Pan115ShareUncertainError,
    Pan115DirectoryError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115PermanentError,
    Pan115TransientError,
    safe_error_text,
)
from app.services.pipeline_transfer import (
    TransferStage,
    TempSnapshot,
    # 只有转存阶段用它；tests/test_pipeline_engine.py 从 pipeline 模块按名字读，这里显式再导出。
    TRANSFER_RECEIVE_MAX_CHECKS as TRANSFER_RECEIVE_MAX_CHECKS,
)
from app.services.season_alias import (
    SeasonAliasStore, SiblingStore, translate, untranslate,
)
from app.services.share_pick import coverage_from_names, names_work
from app.services.strm import atomic_write_text, build_strm_url
from app.services.telegram_source import INCREMENTAL_SYNC_INTERVAL


logger = logging.getLogger("pipeline")

# 确认走「直接问 Emby 那一季」，读不到才回落到快照。正式环境量过：STRM 写下去
# 2.2 秒 Emby 就报出了那一集，而任务等了 241.4 秒才确认——因为确认只读本地快照，
# 快照又只有 sync_all 才刷新，而 sync_all 只在第 4、12 轮跑。240 秒是结构性下限，
# 不是 Emby 慢。直查一季是 1 次请求 / 24ms，sync_all 是 74 次 / 1.4s。
#
# 回落仍留在第 4、12 轮：电影没有季，全新剧集的快照里还没有 season_item_id，
# 这两种情况直查无从下手。
_EMBY_STUB_SYNC_ATTEMPTS = frozenset({4, 12})
# 直查没找到自己那个文件，多半是合并后的那次扫描早于 STRM 落盘。补发一次扫描，
# 它自己也是合并的，所以一批里只会真发一次。
_EMBY_RESCAN_ATTEMPTS = frozenset({2, 6})
# 同一季的列表在这个窗口内共用一次请求：整季转存的 16 集因此只问 Emby 一次。
_EMBY_PROBE_CACHE_SECONDS = 10.0
# Emby 首次报出新文件只要两三秒，60 秒的首轮纯属空等。
_EMBY_FIRST_POLL_SECONDS = 15
_EMBY_POLL_SECONDS = 60
# 残件的 FullRefresh 几秒就回来，不必等满一轮。
_EMBY_REPAIR_POLL_SECONDS = 15
_EMBY_MAX_ATTEMPTS = 20


def next_local_cron(cron_expression: str, now: Optional[datetime] = None) -> datetime:
    """Return the next Cron occurrence in the application local timezone."""
    current = now or datetime.now().astimezone()
    following = croniter(cron_expression, current).get_next(datetime)
    if following.tzinfo is None:
        following = following.replace(tzinfo=current.tzinfo)
    return following


# The two reasons MediaAuto prewarms without being asked: an Emby sync turning
# up episodes that are newly missing, and the first fill after a subscription is
# created.  Everything else is somebody pressing a button.
AUTOMATIC_PREWARM_REASONS = {"emby_new_missing", "subscription_initial"}


class PipelineEngine:
    """Single-process persistent ingestion worker with restart-safe stage boundaries."""

    def __init__(
        self,
        conn: Any,
        subscription_repo: Any,
        drive_repo: Any,
        media_repo: Any,
        config: Any,
        tmdb_client: Any,
        notify_router: Any,
    ):
        self.conn = conn
        self.subscription_repo = subscription_repo
        self.drive_repo = drive_repo
        self.media_repo = media_repo
        self.config = config
        self.tmdb = tmdb_client
        self.notify = notify_router
        self.store = PipelineStore(conn)
        self.snapshots = SnapshotStore(conn)
        self.resources = ResourceCatalog(conn)
        self.season_aliases = SeasonAliasStore(conn)
        self.library_sync = EmbyLibrarySyncService(media_repo, self.snapshots)
        self.organizer = AutoOrganizer()
        self.worker_task: Optional[asyncio.Task] = None
        self.scheduler_task: Optional[asyncio.Task] = None
        self.closed = False
        self._last_pansou_fetch_at: Optional[datetime] = None
        # 同 JobCenter._pruned_at：monotonic() 是开机以来的秒数，0.0 在
        # 刚开机的机器上会被误读成「刚清理过」。
        self._pruned_events_at: float = float("-inf")
        self._pruned_caches_at: float = float("-inf")
        # (server_id, season_item_id) -> (读到的时刻, 这一季的 Emby item)。整季
        # 转存的一批集共用同一次列季请求，别一集问一遍。
        self._season_probe_cache: Dict[Tuple[str, str], Tuple[float, List[Any]]] = {}
        self.telegram_source: Any = None
        self.job_center: Any = None

    _RESOURCE_SEARCH_STATES = {
        TaskState.PENDING_SEARCH.value,
        TaskState.SEARCHING.value,
        TaskState.WAITING_RESOURCE.value,
        TaskState.AWAITING_SELECTION.value,
    }

    def reload(self, config: Any, tmdb_client: Any) -> None:
        self.config = config
        self.tmdb = tmdb_client

    def start(self) -> None:
        if self.worker_task and not self.worker_task.done():
            return
        cleanup = self.store.sanitize_candidates()
        if cleanup["deleted"] or cleanup["requeued"]:
            logger.warning(
                "Removed %s irrelevant candidates and requeued %s tasks",
                cleanup["deleted"], cleanup["requeued"],
            )
        recovered = self.store.recover_expired_leases()
        if recovered:
            logger.info("Recovered %s tasks interrupted by the previous worker", recovered)
        self.closed = False
        self.worker_task = asyncio.create_task(self._worker_loop(), name="pipeline-worker")
        self.scheduler_task = asyncio.create_task(self._scheduler_loop(), name="pipeline-scheduler")

    async def stop(self) -> None:
        self.closed = True
        for task in (self.worker_task, self.scheduler_task):
            if task:
                task.cancel()
        for task in (self.worker_task, self.scheduler_task):
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self.worker_task = None
        self.scheduler_task = None

    async def _worker_loop(self) -> None:
        while not self.closed:
            task = self.store.acquire_next(lease_seconds=180)
            if not task:
                await asyncio.sleep(1)
                continue
            try:
                await self.process(task)
            except Pan115CircuitOpenError as exc:
                current = self.store.get_task(task["id"])
                resume = self._resume_state(current["state"])
                if current["state"] == resume.value:
                    self.store.release(task["id"], utcnow() + timedelta(seconds=exc.retry_after))
                else:
                    self.store.transition(
                        task["id"], resume, "risk_control",
                        f"115 风控保护暂停任务，将在 {exc.retry_after} 秒后继续",
                        next_run_at=utcnow() + timedelta(seconds=exc.retry_after),
                    )
            except Pan115CredentialError as exc:
                self.store.fail(
                    task["id"], "transfer", "credential_invalid", str(exc), True,
                    self._resume_state(task["state"]),
                )
            except asyncio.CancelledError:
                self.store.release(task["id"], utcnow())
                raise
            except Exception as exc:
                self._persist_task_failure(task, exc)

    def _persist_task_failure(self, task: Dict[str, Any], exc: Exception) -> None:
        """把一次执行失败记到这条任务头上。

        整理阶段会一次认领一批同目标目录的任务，其中一条出错不该拖垮整批，
        也不该记到 worker 当时拿在手里的那条上——所以这段从 worker 循环里
        拆出来，按任务 id 复用。
        """
        logger.exception("Pipeline task %s failed at state %s", task["id"], task["state"])
        try:
            current = self.store.get_task(task["id"])
            if isinstance(exc, (ValueError, FileExistsError, KeyError)):
                self.store.fail(
                    task["id"], self._stage(current["state"]), "non_retryable_error",
                    str(exc), False, self._resume_state(current["state"]),
                )
            elif isinstance(exc, Pan115PermanentError):
                # 115 已经把话说死了：同一个请求再发一次还是同一个回答。排一轮
                # 5/15/60 分钟的自动重试只是把那句话推迟一小时再听一遍，中间
                # 这条任务一直占着位子。直接落 failed，但 retryable 留着——换源
                # 或者改完配置之后，手动重试这条路仍然是通的。
                self.store.fail(
                    task["id"], self._stage(current["state"]), exc.code,
                    safe_error_text(exc), True, self._resume_state(current["state"]),
                )
            elif isinstance(exc, Pan115TransientError):
                self._schedule_business_retry(
                    current, safe_error_text(exc), "provider_unavailable",
                )
            elif isinstance(exc, Pan115DirectoryError):
                self._schedule_business_retry(current, str(exc), exc.code)
            else:
                self._schedule_business_retry(current, str(exc))
        except Exception:
            logger.exception("Could not persist failure for task %s", task["id"])

    EVENT_PRUNE_INTERVAL_SECONDS = 300

    async def _flush_ingest_notices(self) -> None:
        """把安静下来的入库批次各发一条 Telegram 通知。

        这件事原本写在 ``_confirm_emby`` 里，Emby 认出一集就发一条——一个整包
        落地就是一分钟 16 条，每条只差两个数字。挪到调度循环之后，一部作品
        一批只发一条；批次攒在库里而不是内存里，重启也不会把它丢掉。
        """

        try:
            batches = self.store.ingest_notices_due()
        except Exception:
            logger.exception("待播报的入库批次读取失败")
            return
        for rows in batches:
            subscription_id = rows[0]["subscription_id"]
            try:
                if self.config.enableTgNotify:
                    await self.notify.send(
                        format_ingest_batch(rows),
                        photo=self._ingest_poster(subscription_id),
                    )
                # 开关关着也要标。不标的话，哪天打开就会把积压的历史当成新
                # 消息一次全推出来。
                self.store.mark_ingest_notified([row["id"] for row in rows])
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
        self.store.prune_task_events(
            int(getattr(self.config, "taskEventRetentionDays", 0))
        )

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

    async def _scheduler_loop(self) -> None:
        # Let the HTTP service become ready before migration-triggered external work starts.
        await asyncio.sleep(2)
        while not self.closed:
            now = utcnow()
            rows = self.conn.execute("SELECT * FROM automation_schedule WHERE enabled = 1").fetchall()
            for row in rows:
                next_run = parse_iso(row["next_run_at"])
                if next_run and now < next_run:
                    continue
                try:
                    if self.job_center:
                        self.job_center.enqueue_automation(row["id"], "scheduled")
                    elif row["id"] == "emby.sync":
                        await self.sync_library_and_prewarm()
                    elif row["id"] == "subscription.reconcile":
                        await self.reconcile_all(sync_emby=True)
                    following = next_local_cron(row["cron"])
                    with self.conn:
                        self.conn.execute(
                            "UPDATE automation_schedule SET last_run_at = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
                            (iso(now), iso(following), iso(), row["id"]),
                        )
                except Exception:
                    logger.exception("Automation %s failed", row["id"])
            await self._refresh_pansou_health_if_due(now)
            self._prune_caches_if_due()
            self._prune_task_events_if_due()
            await self._flush_ingest_notices()
            if self.telegram_source:
                try:
                    if self.job_center:
                        cutoff = iso(utcnow() - INCREMENTAL_SYNC_INTERVAL)
                        due_channels = self.conn.execute(
                            """SELECT id FROM telegram_channel
                               WHERE enabled = 1 AND access_state IN ('available', 'retrying')
                                 AND (last_synced_at IS NULL OR last_synced_at <= ?)
                                 AND (next_retry_at IS NULL OR next_retry_at <= ?)
                                 AND NOT EXISTS (
                                       SELECT 1 FROM telegram_recent_index_channel recent
                                        WHERE recent.channel_id = telegram_channel.id
                                          AND recent.state IN ('pending', 'running')
                                 )
                               ORDER BY COALESCE(last_synced_at, created_at)
                               LIMIT 10""",
                            (cutoff, iso(now)),
                        ).fetchall()
                        for channel in due_channels:
                            self.job_center.enqueue_telegram_sync(
                                channel["id"], "incremental", "scheduled"
                            )
                    else:
                        self.telegram_source.enqueue_due_incremental()
                        await self.telegram_source.process_one_sync()
                except Exception:
                    logger.exception("Telegram source scheduler failed")
            await asyncio.sleep(30)

    def _pansou(self) -> Optional[PansouSearchEngine]:
        if not self.config.pansouAPIAddress:
            return None
        return PansouSearchEngine(
            self.config.pansouAPIAddress, self.config.httpProxy,
            CredentialStore.get("pansou.api_token"),
        )

    async def _refresh_pansou_health_if_due(self, now: datetime, force: bool = False) -> None:
        previous = self.store.pansou_runtime()
        last = parse_iso(previous.get("last_checked_at"))
        if not force and last and now - last < timedelta(minutes=5):
            return
        engine = self._pansou()
        if not engine:
            self.store.save_pansou_runtime(healthy=0, last_checked_at=iso(now), error_code="not_configured")
            return
        try:
            data = await engine.health()
            self.store.save_pansou_runtime(
                healthy=bool(data.get("status") == "ok" or data.get("healthy", False)),
                auth_enabled=bool(data.get("auth_enabled", data.get("authEnabled", False))),
                channel_count=int(data.get("channels_count", data.get("channelCount", 0)) or 0),
                plugin_count=int(data.get("plugin_count", data.get("pluginCount", 0)) or 0),
                last_checked_at=iso(now), error_code=None,
            )
        except PansouSearchError:
            self.store.save_pansou_runtime(healthy=0, last_checked_at=iso(now), error_code="unavailable")

    async def process(self, task: Dict[str, Any]) -> None:
        state = TaskState(task["state"])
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
            elif state == TaskState.PENDING_EMBY:
                await self._request_emby(task)
            elif state == TaskState.AWAITING_EMBY:
                await self._confirm_emby(task)
            else:
                self.store.release(task["id"])

    async def reconcile_all(self, sync_emby: bool = False) -> Dict[str, int]:
        if sync_emby:
            await self.sync_library_and_prewarm()
        created = 0
        checked = 0
        for subscription in self.subscription_repo.fetch_all():
            if not subscription.get("enabled"):
                continue
            result = await self.reconcile_subscription(subscription)
            checked += 1
            created += result["created"]
        return {"subscriptions": checked, "created": created}

    async def sync_library_and_prewarm(self, force: bool = False) -> Dict[str, Any]:
        subscriptions = [
            item for item in self.subscription_repo.fetch_all()
            if item.get("enabled") and item.get("kind") == "tv"
        ]
        before = {
            item["id"]: (
                self.snapshots.aired_episodes(int(item["tmdb_id"]))
                - self.snapshots.present_episodes(int(item["tmdb_id"]))
            )
            for item in subscriptions
        }
        result = await self.library_sync.sync_all(force=force)
        queued = 0
        for subscription in subscriptions:
            if queued >= 20:
                break
            after = (
                self.snapshots.aired_episodes(int(subscription["tmdb_id"]))
                - self.snapshots.present_episodes(int(subscription["tmdb_id"]))
            )
            new_missing = sorted(after - before.get(subscription["id"], set()))
            if new_missing:
                # Materialize the new missing episodes before checking whether
                # the structured catalog can already satisfy them.  This is
                # still local/TMDB work; it does not touch PanSou or 115.
                await self.reconcile_subscription(subscription)
            seasons = sorted({season for season, _ in new_missing})
            for season in seasons:
                if queued >= 20:
                    break
                queued += self.prewarm_subscription(
                    subscription, season=season, priority=80,
                    reason="emby_new_missing", max_jobs=20 - queued,
                )
        result["prewarmQueued"] = queued
        return result

    def prewarm_allowed(self, reason: str) -> bool:
        """Whether ``resourcePrewarmScope`` lets an automatic prewarm through.

        A manual prewarm is never gated.  The setting describes what MediaAuto
        does on its own, not what an administrator is allowed to ask for.
        """
        if reason not in AUTOMATIC_PREWARM_REASONS:
            return True
        scope = getattr(self.config, "resourcePrewarmScope", "") or "subscriptions"
        if scope == "disabled":
            return False
        if scope == "missing":
            return reason == "emby_new_missing"
        return True

    def prewarm_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
        priority: int = 60,
        reason: str = "subscription",
        max_jobs: int = 3,
        force: bool = False,
    ) -> int:
        """Schedule conservative local-catalog misses for one subscription.

        Automatic callers use ``force=False``.  They must have a current
        missing pipeline task with no structured local candidate.  Manual
        prewarm remains intentionally forceful so an administrator can refresh
        a stale result on demand.
        """

        if not self.prewarm_allowed(reason):
            return 0
        queries = self.resource_prewarm_queries(
            subscription, season=season, force=force,
        )
        queued = 0
        for query in queries:
            if queued >= max(1, max_jobs):
                break
            result = self.resources.schedule_fetch(
                "pansou", query["title"], subscription.get("kind") or "tv",
                query["season"],
                priority=priority, reason=reason, force=force,
            )
            # The budget is outbound queries, not subscriptions or cache hits.
            queued += int(bool(result.get("externalQuery")))
        return queued

    def resource_prewarm_queries(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
        force: bool = False,
    ) -> List[Dict[str, Any]]:
        """Build a deterministic title/season query plan without I/O."""

        if force:
            seasons = [int(season if season is not None else (subscription.get("season") or 0))]
        else:
            eligibility = self.resource_refresh_eligibility(subscription, season=season)
            if not eligibility["eligible"]:
                return []
            seasons = eligibility["seasons"]
        titles = self._titles(subscription)[:3]
        return [
            {"title": title, "season": target_season}
            for target_season in seasons
            for title in titles
        ]

    def resource_refresh_eligibility(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Determine whether local structured resources leave a real gap.

        This method reads SQLite only.  It deliberately does not call PanSou,
        Telegram, Emby, TMDB, or 115 so it is safe for frequent reconciliation
        and for the periodic scheduler's candidate scan.
        """

        if not subscription.get("enabled") or subscription.get("archived_at"):
            return {"eligible": False, "reason": "inactive", "seasons": [], "missingCount": 0, "waitingCount": 0}
        self.resources.classify_for_subscription(subscription)
        missing: List[Dict[str, Any]] = []
        waiting = 0
        for task in self.store.list_tasks(subscription_id=subscription["id"], limit=500):
            if task["state"] not in self._RESOURCE_SEARCH_STATES:
                continue
            if season is not None and int(task.get("season") or 0) != int(season):
                continue
            ranked = self.resources.structured_search(
                int(task["tmdb_id"]), task["media_kind"],
                int(task.get("season") or 0), int(task.get("episode") or 0),
                subscription.get("resolution"), subscription.get("quality"), 1,
            )
            invalid = self.store.known_invalid_resources(
                [item["url"] for item in ranked if item.get("transfer_type") == "share"]
            )
            if any(
                item.get("transfer_type") != "share" or item["share_hash"] not in invalid
                for item in ranked
            ):
                continue
            missing.append(task)
            waiting += int(task["state"] == TaskState.WAITING_RESOURCE.value)
        if not missing:
            return {"eligible": False, "reason": "local_candidate_available", "seasons": [], "missingCount": 0, "waitingCount": 0}
        seasons = sorted({int(task.get("season") or 0) for task in missing})
        return {
            "eligible": True,
            "reason": None,
            "seasons": seasons,
            "missingCount": len(missing),
            "waitingCount": waiting,
        }

    def resource_refresh_candidates(self, *, ignore_timing: bool = False) -> List[Dict[str, Any]]:
        """Return locally eligible subscriptions in the stable refresh order."""

        now = utcnow()
        candidates: List[Dict[str, Any]] = []
        for subscription in self.subscription_repo.fetch_all():
            state = self.resource_refresh_state(subscription["id"])
            next_eligible = parse_iso(state.get("next_eligible_at"))
            if not subscription.get("enabled"):
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="inactive",
                    evaluated=True,
                )
                continue
            if not ignore_timing and next_eligible and next_eligible > now:
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="cooldown",
                    evaluated=True,
                )
                continue
            eligibility = self.resource_refresh_eligibility(subscription)
            if not eligibility["eligible"]:
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason=eligibility["reason"],
                    evaluated=True,
                )
                continue
            if any(
                self.resources.has_active_fetch(
                    "pansou", self._titles(subscription), subscription.get("kind") or "tv", target_season,
                )
                for target_season in eligibility["seasons"]
            ):
                self.record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="active_query",
                    evaluated=True,
                )
                continue
            self.record_resource_refresh(subscription["id"], result="eligible", evaluated=True)
            candidates.append({**subscription, "_refresh": {**state, **eligibility}})
        return sorted(
            candidates,
            key=lambda item: (
                -int(item["_refresh"]["waitingCount"]),
                0 if not item["_refresh"].get("last_completed_at") else 1,
                item["_refresh"].get("last_completed_at") or "",
                -int(item["_refresh"]["missingCount"]),
                item["id"],
            ),
        )

    def resource_refresh_state(self, subscription_id: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM subscription_resource_refresh WHERE subscription_id = ?",
            (subscription_id,),
        ).fetchone()
        return dict(row) if row else {}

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
        now = iso()
        current = self.resource_refresh_state(subscription_id)
        values = {
            "last_evaluated_at": now if evaluated else current.get("last_evaluated_at"),
            "last_started_at": now if started else current.get("last_started_at"),
            "last_completed_at": now if completed else current.get("last_completed_at"),
            "last_result": result if result is not None else current.get("last_result"),
            "last_skip_reason": skip_reason,
            "next_eligible_at": iso(next_eligible_at) if next_eligible_at else current.get("next_eligible_at"),
            "last_job_id": job_id if job_id is not None else current.get("last_job_id"),
            "last_error_code": (
                None if clear_error else (
                    error_code if error_code is not None else current.get("last_error_code")
                )
            ),
            "updated_at": now,
        }
        with self.conn:
            self.conn.execute(
                """INSERT INTO subscription_resource_refresh
                   (subscription_id, last_evaluated_at, last_started_at, last_completed_at,
                    last_result, last_skip_reason, next_eligible_at, last_job_id,
                    last_error_code, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(subscription_id) DO UPDATE SET
                     last_evaluated_at=excluded.last_evaluated_at,
                     last_started_at=excluded.last_started_at,
                     last_completed_at=excluded.last_completed_at,
                     last_result=excluded.last_result,
                     last_skip_reason=excluded.last_skip_reason,
                     next_eligible_at=excluded.next_eligible_at,
                     last_job_id=excluded.last_job_id,
                     last_error_code=excluded.last_error_code,
                     updated_at=excluded.updated_at""",
                (subscription_id, *values.values()),
            )

    def resource_refresh_overview(self) -> Dict[str, Any]:
        row = self.conn.execute(
            """SELECT MAX(last_completed_at) AS last_completed_at,
                       MAX(last_started_at) AS last_started_at,
                       SUM(CASE WHEN last_result = 'eligible' THEN 1 ELSE 0 END) AS eligible_count,
                       SUM(CASE WHEN last_result = 'skipped' THEN 1 ELSE 0 END) AS skipped_count,
                       MIN(CASE WHEN last_error_code = 'rate_limited'
                                THEN next_eligible_at END) AS rate_limited_until
                  FROM subscription_resource_refresh"""
        ).fetchone()
        queued = self.conn.execute(
            """SELECT COUNT(*) AS n FROM resource_fetch_job
               WHERE provider = 'pansou' AND state IN ('pending', 'running')"""
        ).fetchone()
        return {
            "lastCompletedAt": row["last_completed_at"] if row else None,
            "lastStartedAt": row["last_started_at"] if row else None,
            "eligibleCount": int(row["eligible_count"] or 0) if row else 0,
            "skippedCount": int(row["skipped_count"] or 0) if row else 0,
            "rateLimitedUntil": row["rate_limited_until"] if row else None,
            "queueDepth": int(queued["n"] or 0),
        }

    async def _process_resource_fetch(self) -> None:
        job = self.resources.acquire_fetch()
        if not job:
            return
        now = utcnow()
        if self._last_pansou_fetch_at:
            elapsed = (now - self._last_pansou_fetch_at).total_seconds()
            if elapsed < 2:
                await asyncio.sleep(2 - elapsed)
        engine = self._pansou()
        if not engine:
            self.resources.finish_fetch(job, "failed", error_code="not_configured")
            return
        try:
            self._last_pansou_fetch_at = utcnow()
            hits = await engine.search(
                job["query_text"], int(job.get("season") or 0) or None
            )
            query_id = self.resources.finish_fetch(job, "success", len(hits))
            self.resources.ingest_pansou(query_id, hits)
            self.classify_collected_resources(query=str(job.get("query_text") or ""))
        except PansouSearchError as exc:
            self.resources.finish_fetch(
                job, "failed",
                error_code="rate_limited" if exc.status_code == 429 else "unavailable",
                retry_after=exc.retry_after,
            )

    def classify_collected_resources(self, query: Optional[str] = None) -> Dict[str, int]:
        """Associate newly collected shares with known subscriptions only.

        This is a local SQLite operation.  A successful PanSou/TG collection
        wakes matching waiting tasks, but does not enqueue another provider
        request or retry any historical failure.

        整段是同步的——``def`` 而不是 ``async def``，函数体里不可能有 await。
        所以它的墙上时间就是它按住事件循环的时间，不用再拿 CPU 时间去分辨
        「在等」还是「在算」。三个调用点都从这层壳走，埋在这里一次管全部。
        """
        with span("pipeline.classify"):
            return self._classify_collected_resources(query)

    def _classify_collected_resources(
        self, query: Optional[str] = None
    ) -> Dict[str, int]:
        target = normalize_title(query or "")
        bound = woken = refreshed = checked = 0
        needs_alias: List[str] = []
        # 同族名单还没建过的剧也要探一次——季号对得上不代表 TMDB 没把它拆成
        # 好几条，「完美世界合集篇」正是这么被吸进《完美世界》的。
        needs_siblings: List[str] = []
        with span("classify.siblings"):
            known_siblings = SiblingStore(self.conn).known_owners()
        for subscription in self.subscription_repo.fetch_all():
            if not subscription.get("enabled"):
                continue
            titles = self._titles(subscription)
            if target and not any(
                target in normalize_title(title) or normalize_title(title) in target
                for title in titles if normalize_title(title)
            ):
                continue
            checked += 1
            with span("classify.match"):
                added = self.resources.classify_for_subscription(subscription)
            if subscription.get("kind") == "tv":
                with span("classify.seasons"):
                    unmapped = self.resources.unmapped_publisher_seasons(subscription)
                if unmapped:
                    needs_alias.append(str(subscription["id"]))
                elif int(subscription["tmdb_id"]) not in known_siblings:
                    needs_siblings.append(str(subscription["id"]))
            if not added:
                continue
            bound += added
            woken += self.store.wake_waiting_resources(
                int(subscription["tmdb_id"]), subscription["kind"],
                int(subscription.get("season") or 0) or None,
            )
            refreshed += self.refresh_awaiting_selection_candidates(
                subscription,
                season=int(subscription.get("season") or 0) or None,
            )
        # 分类循环走完了才排队：``classify_for_subscription`` 里绝不能打 TMDB。
        self._enqueue_season_alias_probes(needs_alias)
        # 只为建名单的那一批放到一周一次：名单建起来就基本不变了，而季号对照
        # 是每天都值得再试一次的事。
        self._enqueue_season_alias_probes(needs_siblings, days=7)
        return {
            "subscriptions": checked,
            "bindings": bound,
            "woken": woken,
            "refreshed": refreshed,
        }

    def _enqueue_season_alias_probes(
        self, subscription_ids: Sequence[str], days: int = 1
    ) -> None:
        """给还没对照过的剧排一个探测作业，``days`` 天最多一次。

        探不出结果的剧（证据不够，比如资源都没有发布日期）不会留下任何一行
        ``season_alias``——没有节流的话，每一轮分类都会替它再打一遍 TMDB。
        """

        if not subscription_ids or not self.job_center:
            return
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        for subscription_id in dict.fromkeys(subscription_ids):
            recent = self.conn.execute(
                """SELECT 1 FROM job_run
                    WHERE kind = 'season_alias_probe' AND target_id = ?
                      AND COALESCE(completed_at, created_at) > ?
                    LIMIT 1""",
                (subscription_id, cutoff),
            ).fetchone()
            if recent:
                continue
            try:
                self.job_center.enqueue_season_alias_probe(subscription_id, "auto")
            except Exception:
                logger.exception("排队剧集映射探测失败：%s", subscription_id)

    # 收工的订阅不再刷新 TMDB 剧集缓存，所以这个结论不能永久有效。一周一次
    # 全量重算，是「几乎不再打扰 TMDB」和「不会永远错下去」之间的取舍。
    SETTLED_RECHECK_MAX_AGE = timedelta(days=7)

    def subscription_settled(self, subscription: Dict[str, Any]) -> bool:
        """Whether this subscription has finished for good.

        A show that stopped airing will not get another episode, so once every
        aired one is on the shelf and no task is still moving, there is nothing
        left for reconciliation to find.  Asking TMDB for the same season list
        every half hour only produces the same answer, and the wall goes on
        promising 「订阅中」 for work that will never happen again.

        Everything here comes from local caches -- no TMDB, Emby, PanSou or 115
        request is made -- so this is cheap enough to ask on every pass.  It is
        also self-releasing: lose an episode in Emby and the missing set stops
        being empty, which puts the subscription straight back to work without
        anyone having to clear a flag.
        """

        if not subscription.get("enabled") or subscription.get("archived_at"):
            return False
        tmdb_id = subscription.get("tmdb_id")
        if not tmdb_id:
            return False
        if self.store.has_unsettled_task(subscription["id"]):
            return False
        if subscription.get("kind") == "movie":
            # A movie has no 完结 to reach; being in the library is all of it.
            return bool(self.snapshots.media_by_tmdb(int(tmdb_id), "movie"))
        if not series_ended(self.snapshots.series_status(int(tmdb_id))):
            return False
        season = int(subscription["season"]) if subscription.get("season") else None
        # 「一集不缺」是拿本地的已播集表比出来的，表是空的或者太旧，比出来的
        # 「不缺」就不作数。收工之后没人再刷新这张表，所以过期即失效——最坏情况
        # 一周之内它自己会回来重新核对一次，而不是永远卡在一个错误的结论上。
        fetched_at = self.snapshots.tmdb_episodes_fetched_at(int(tmdb_id), season)
        if not fetched_at or utcnow() - fetched_at > self.SETTLED_RECHECK_MAX_AGE:
            return False
        present = self.snapshots.present_episodes(int(tmdb_id))
        aired = self.snapshots.aired_episodes(int(tmdb_id))
        if not present or not aired:
            return False
        return not MissingEpisodeCalculator.calculate(
            aired,
            present,
            [season] if season else [],
            int(subscription.get("start_episode") or 1),
        )

    async def reconcile_subscription(
        self, subscription: Dict[str, Any], *, force: bool = False,
    ) -> Dict[str, int]:
        # A finished, fully collected subscription has no work left to find.
        # force belongs to the button the user presses themselves -- 重新开始
        # asks for the whole thing again, and that request outranks this.
        if not force and self.subscription_settled(subscription):
            return {"created": 0, "adopted": 0, "prewarmQueued": 0, "settled": True}
        tmdb_id = int(subscription["tmdb_id"])
        created = 0
        present: Set[Tuple[int, int]] = set()
        first_air_date: Optional[str] = None
        poster_path: Optional[str] = None
        if subscription.get("kind") == "movie":
            if self.snapshots.media_by_tmdb(tmdb_id, "movie"):
                # A movie task carries season 0, episode 0.
                present = {(0, 0)}
            else:
                _, was_created = self.store.create_task(subscription, 0, 0)
                created += int(was_created)
        else:
            if not self.tmdb:
                raise RuntimeError("TMDB API Key 未配置，无法计算已播出缺集")
            details = await self.tmdb.tv_show_details(tmdb_id)
            first_air_date = details.first_air_date
            poster_path = tmdb_poster_path(details.poster_path)
            seasons = [int(subscription["season"])] if subscription.get("season") else [
                int(season) for season in details.expected_episodes if int(season) > 0
            ]
            fetched_at = iso()
            for season in seasons:
                cached = self.snapshots.tmdb_season_fetched_at(tmdb_id, season)
                if not cached or utcnow() - cached > timedelta(hours=6):
                    episodes = await self.tmdb.season_episodes(tmdb_id, season)
                    for episode in episodes:
                        episode["fetched_at"] = fetched_at
                    self.snapshots.replace_tmdb_episodes(tmdb_id, episodes)
            present = self.snapshots.present_episodes(tmdb_id)
            missing = MissingEpisodeCalculator.calculate(
                self.snapshots.aired_episodes(tmdb_id),
                present,
                seasons,
                int(subscription.get("start_episode") or 1),
            )
            for key in missing:
                _, was_created = self.store.create_task(subscription, key.season, key.episode)
                created += int(was_created)
        # Adoption runs after creation so a task created moments ago for an
        # episode the snapshot already holds is settled in the same pass
        # rather than surviving until the next one.
        adopted = self.store.adopt_present_episodes(subscription["id"], present)
        with self.conn:
            # 整理 names the library folder from this date and looks nothing up
            # itself, so a subscription that arrived without one -- everything
            # created by 追更订阅, and everything predating the column -- would
            # file the show with no year at all, which Emby then fails to match.
            # COALESCE keeps whatever the subscriber already supplied.
            # poster_path comes along for the ride: 入库通知 puts the poster on
            # the card, and the details call above already carries one.  Only
            # TV reaches this branch, which is exactly where the gap was --
            # a movie subscription stores its poster when it is created.
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = ?, "
                "first_air_date = COALESCE(first_air_date, ?), "
                "poster_path = COALESCE(poster_path, ?) WHERE id = ?",
                (iso(), first_air_date, poster_path, subscription["id"]),
            )
        # Reconciliation only computes the local missing-media state.  Provider
        # retrieval is initiated explicitly by creation/recovery, new Emby
        # misses, a manual prewarm, or the conservative 12-hour refresh job.
        return {"created": created, "adopted": adopted, "prewarmQueued": 0, "settled": False}

    # 「资源库里没有」这句话，一条任务只说一次。等一部周更番的下一集可以等上
    # 几十天，期间每隔几分钟就被唤醒重查一遍——结论一次没变过。
    _NO_LOCAL_RESOURCE = (
        "资源库暂无已结构化且覆盖目标季集的资源；可在订阅详情预热或在资源库完成分类"
    )

    def _waiting_resource_detail(self, subscription: Dict[str, Any]) -> str:
        """为什么等——库里真没有，还是有但翻不动。

        《沧元图》那 10 条标着第 2 季的资源就在库里躺着，``structured_search`` 按
        ``coverage.season = task.season`` 找，永远找不到它们。这时候还说「资源库
        暂无」，是在撒谎；人看不出该去点哪里。

        第三种「有，只是链接刚被判失效」不走这里：那种等的不是资源，是一个到点
        自己失效的判定，落点也不该是「等待资源」——见 ``_wait_for_link_verdicts``。
        """

        if subscription.get("kind") != "tv":
            return self._NO_LOCAL_RESOURCE
        seasons = self.resources.pending_publisher_seasons(subscription)
        if not seasons:
            return self._NO_LOCAL_RESOURCE
        count = self.resources.pending_season_resource_count(subscription, seasons)
        if not count:
            return self._NO_LOCAL_RESOURCE
        label = "、".join(f"第 {season} 季" for season in seasons)
        return (
            f"资源库有 {count} 条标着{label}的资源，编号还没和 TMDB 对上；"
            f"去「更多 → 剧集映射」指一个 TMDB 条目"
        )

    async def _search(self, task: Dict[str, Any]) -> None:
        # 进入 searching 不记事件：它和紧随其后的结论之间只隔几十毫秒，说的还
        # 是同一件事的上半句。真正有信息的是结论——选中了哪条，或者还是没有。
        self.store.transition(
            task["id"], TaskState.SEARCHING, "search", "开始检索本地统一资源库",
            quiet=True,
        )
        subscription = self._subscription(task["subscription_id"])
        if not subscription.get("enabled"):
            self.store.transition(
                task["id"], TaskState.PENDING_SEARCH, "search",
                "订阅已暂停，等待恢复后继续搜索",
            )
            return
        # A pipeline task never calls PanSou/Telegram directly.  Collection and
        # classification happen before this point; here we choose only from the
        # local, canonical resource catalog.
        ranked, dead_links = self._catalog_candidates_and_dead_links(
            task, subscription,
        )
        # 「季号是解析兜底猜出来的」那几条候选，这里不再排除。曾经排除过，判据
        # 是「这部剧还有没跟 TMDB 对上号的季」——那个条件挂错了地方：一部剧的
        # 季号刚全部对上号的那一刻，恰恰证明它两套编号不是一回事，最不该在这时
        # 候放行；而八部一条对照都没有的剧反倒一路畅通。真正的判据在转存前
        # （``_season_reads_right``）：那时候读一眼包里的文件名就有答案，不必在
        # 这里猜。
        candidates = self.store.replace_candidates(task["id"], ranked)
        if not candidates:
            if dead_links:
                self._wait_for_link_verdicts(task, dead_links)
                return
            # 已经是时间线上最后一句了就不再说第二遍。第一次要说：那是这条任务
            # 停在这里的原因；之后每一次都只是同一句话的复读。
            detail = self._waiting_resource_detail(subscription)
            self.store.transition(
                task["id"], TaskState.WAITING_RESOURCE, "search", detail,
                quiet=self.store.last_event_detail(task["id"]) == detail,
            )
            return
        # 名次是算出来的：画质、来源数、发布时间依次决定，可信度在
        # structured_search 里做最后一道兜底。既然排序已经排出了第一名，就没有
        # 再请人确认一遍的道理。
        # 旧的 len(high) == 1 也从来不是在筛可信度——结构化候选的
        # high_confidence 一律为真——它筛的只是「候选恰好只有一条」。于是同一集
        # 有两个字幕组发布，反倒比只有一个源更走不动：资源在库里，任务却停在
        # 待选源上等一次点击。
        # 自动排除掉的不能拿来自动选中。一条都不剩时不是「没有资源」——资源就
        # 在眼前，只是认不准它是不是这部剧；交给人。
        usable = [item for item in candidates if not item.get("auto_excluded")]
        if not usable:
            self.store.transition(
                task["id"], TaskState.AWAITING_SELECTION, "search",
                f"这 {len(candidates)} 条候选都被自动排除了（标题含排除词，或者"
                f"同一条消息里有多个链接、认不准哪个是这部剧）；请在这里指定一条",
            )
            return
        self.store.set_fields(task["id"], attempt_count=0)
        self.store.select_candidate(task["id"], usable[0]["id"])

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
            task, subscription, classify=classify,
        )[0]

    def _catalog_candidates_and_dead_links(
        self,
        task: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        classify: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """可用的候选，以及挡下了另外几条的那些失效判定。

        第二份不是给挑选用的，是给交代用的：候选一条不剩时，「库里根本没有」和
        「有，只是链接刚被判失效」是两种完全不同的处境——人要去点的地方不同，
        任务该在什么时候再醒来也不同。判定行里带着过期时间，两件事都靠它。
        """

        if classify:
            self.resources.classify_for_subscription(subscription)
        ranked = self.resources.structured_search(
            int(task["tmdb_id"]), task["media_kind"],
            int(task.get("season") or 0), int(task.get("episode") or 0),
            subscription.get("resolution"), subscription.get("quality"), 100,
        )
        shares = [item for item in ranked if item.get("transfer_type") == "share"]
        invalid_hashes = self.store.known_invalid_resources(
            [item["url"] for item in shares]
        )
        # 刚被判失效的那条也别端上来。``select_candidate`` 本来就会拒收它，端上来
        # 的下场是排序第一名一选就抛错；而这道过滤是会过期的——判定一过期它自己
        # 就回到队列里，和「永久失效」那份名单不是一回事。
        verdicts = self.store.dead_link_verdicts(
            [item.get("health_url") or item["url"] for item in shares]
        )
        usable: List[Dict[str, Any]] = []
        dead: List[Dict[str, Any]] = []
        for item in ranked:
            if item.get("transfer_type") != "share":
                usable.append(item)
                continue
            if item["share_hash"] in invalid_hashes:
                continue
            verdict = verdicts.get(
                resource_url_hash(item.get("health_url") or item["url"])
            )
            if verdict is not None:
                dead.append(verdict)
                continue
            usable.append(item)
        return usable, dead

    def refresh_task_candidates(self, task_id: str) -> Dict[str, Any]:
        """Refresh one manual-selection snapshot from the local resource catalog.

        The command is intentionally restricted to the two pre-transfer manual
        states.  It never enqueues PanSou, Telegram, link-check, or 115 work.
        """

        task = self.store.get_task(task_id)
        allowed = {
            TaskState.WAITING_RESOURCE.value,
            TaskState.AWAITING_SELECTION.value,
        }
        if task["state"] not in allowed:
            raise ValueError("当前阶段不能刷新人工候选")
        subscription = self._subscription(task["subscription_id"])
        candidates = self._local_catalog_candidates(task, subscription)
        existing = self.store.candidates(task_id)
        existing_keys = {
            (item.get("share_hash"), item.get("origin_id")) for item in existing
        }
        candidate_keys = {
            (item.get("share_hash"), item.get("origin_id")) for item in candidates
        }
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
                subscription["id"], TaskState.AWAITING_SELECTION.value,
                season, season,
            ),
        ).fetchall()
        refreshed = 0
        for row in rows:
            result = self.refresh_task_candidates(row["id"])
            refreshed += int(result["changed"])
        return refreshed

    def _schedule_search_retry(
        self, task: Dict[str, Any], reason: str, network_error: bool = False
    ) -> None:
        attempts = int(task.get("attempt_count") or 0) + 1
        delays = (300, 900, 1800, 7200) if network_error else (1800, 7200, 21600, 86400)
        delay = delays[min(attempts - 1, len(delays) - 1)]
        self.store.transition(
            task["id"], TaskState.PENDING_SEARCH, "search",
            f"{reason}；将在 {delay // 60} 分钟后自动重试",
            {"attempt_count": attempts}, utcnow() + timedelta(seconds=delay),
        )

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
                task["id"], stage,
                "automatic_retry_exhausted"
                if error_code == "transient_error"
                else f"{error_code}_retry_exhausted",
                f"自动重试已用尽：[{error_code}] {detail}", True, resume,
            )
            return
        delay = delays[attempts - 1]
        self.store.transition(
            task["id"], resume, stage,
            f"临时错误，将在 {delay // 60} 分钟后自动重试：[{error_code}] {detail}",
            {"attempt_count": attempts}, utcnow() + timedelta(seconds=delay),
        )

    @cached_property
    def transfer(self) -> TransferStage:
        return TransferStage(self)

    # 转存阶段的实现搬去了 pipeline_transfer.TransferStage，这些转发留给
    # process() 和直接调用它们的测试。
    SHARED_TRANSFER_NOTES = TransferStage.SHARED_TRANSFER_NOTES
    SNAPSHOT_MAX_DIRECTORIES = TransferStage.SNAPSHOT_MAX_DIRECTORIES

    async def _submit_transfer(self, task: Dict[str, Any]) -> None:
        return await self.transfer._submit_transfer(task)

    async def _confirm_transfer(self, task: Dict[str, Any]) -> None:
        return await self.transfer._confirm_transfer(task)

    async def _rearm_retry_transfer(
        self, task: Dict[str, Any], client: Pan115Client, transfer_id: str,
    ) -> None:
        return await self.transfer._rearm_retry_transfer(task, client, transfer_id)

    def _fail_unmatched_transfer(
        self,
        task: Dict[str, Any],
        transfer: Dict[str, Any],
        completion_term: str,
    ) -> None:
        return self.transfer._fail_unmatched_transfer(task, transfer, completion_term)

    async def _snapshot_temp(
        self, client: Pan115Client, target_dir: Optional[str] = None
    ) -> "TempSnapshot":
        return await self.transfer._snapshot_temp(client, target_dir)

    def _completed_transfer_answers(
        self, task: Dict[str, Any], url: str, drive_id: str,
    ) -> Tuple[bool, Optional[str]]:
        return self.transfer._completed_transfer_answers(task, url, drive_id)

    def _schedule_invalid_share_retry(self, task: Dict[str, Any], detail: str) -> None:
        return self.transfer._schedule_invalid_share_retry(task, detail)

    async def _recover_duplicate_received_files(
        self,
        task: Dict[str, Any],
        client: Pan115Client,
        transfer: Dict[str, Any],
        target_dir: str,
    ) -> List[Dict[str, Any]]:
        return await self.transfer._recover_duplicate_received_files(
            task, client, transfer, target_dir
        )

    def _provider_transfer_fields(
        self, result: Dict[str, Any], target_cid: Optional[str], checked_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.transfer._provider_transfer_fields(result, target_cid, checked_at)

    async def _pansou_check(
        self, candidates: Sequence[Dict[str, Any]], *, force: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Check uncached links once and persist only compact per-link state.

        ``force`` ignores a live cache entry.  Corroborating a 115 failure has
        to ask PanSou again: the cached verdict is usually the ``ok`` that let
        this transfer be submitted seconds earlier, and reading it back would
        only make 115 agree with itself.
        """
        now = utcnow()
        prepared = [
            (
                item,
                resource_url_with_access(item["url"], item.get("_access_code")),
            )
            for item in candidates
            if (item.get("transfer_type") or transfer_type_for_url(item.get("url") or "")) == "share"
        ]
        if not prepared:
            return {}
        check_urls = [checked_url for _, checked_url in prepared]
        cached = self.store.link_health_for(check_urls)
        due = []
        for item, checked_url in prepared:
            current = cached.get(resource_url_hash(checked_url))
            expires = parse_iso(current.get("expires_at")) if current else None
            if not force and current and (expires is None or expires > now):
                continue
            due.append(item)
        if due:
            engine = self._pansou()
            if not engine:
                raise PansouSearchError("盘搜地址未配置")
            raw = await engine.check_links([
                engine.split_share_link(
                    resource_url_with_access(item["url"], item.get("_access_code"))
                )
                for item in due
            ])
            by_url = {check.url: check for check in raw}
            records = []
            for item in due:
                checked_url = resource_url_with_access(item["url"], item.get("_access_code"))
                request = engine.split_share_link(checked_url)
                check = by_url.get(request["url"])
                records.append({
                    "url": checked_url, "state": check.state if check else "uncertain",
                    "summary": check.summary if check else "未返回该链接的检测结果",
                    "checked_at": check.checked_at if check else iso(now),
                    "expires_at": check.expires_at if check else iso(now + timedelta(minutes=30)),
                    "cache_hit": check.cache_hit if check else False,
                })
            self.store.cache_link_health(records)
            cached = self.store.link_health_for(check_urls)
        return cached

    def _wait_for_link_verdicts(
        self, task: Dict[str, Any], verdicts: Sequence[Dict[str, Any]],
    ) -> None:
        """能对上的资源都在，只是链接刚被判失效——等判定过期再搜一次。

        不落到「等待资源」：那一格醒来靠的是「有新资源绑上了这个订阅」
        （``wake_waiting_resources`` 只在分类真绑上东西时才叫醒它），而这里等的
        是一个到点自己失效的判定，没有任何新资源需要出现。挂在待搜索上、把闹钟
        定在判定过期那一刻，才是这件事真实的样子——转存前发现分享失效时
        （``_schedule_search_after_link_expiry``）走的也是这条路。

        说清楚也同样要紧：「资源库暂无」会让人去补一份其实早就躺在库里的资源。
        """

        expiries = [
            moment for moment in (
                parse_iso(verdict.get("expires_at")) for verdict in verdicts
            ) if moment is not None
        ]
        run_at = min(expiries) if expiries else utcnow() + timedelta(minutes=30)
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        detail = (
            f"资源库有 {len(verdicts)} 条能对上的资源，链接刚被判定失效；"
            f"等这次判定过期后会自动重试，也可以在这一集里手动指定别的来源"
        )
        self.store.transition(
            task["id"], TaskState.PENDING_SEARCH, "link_check", detail,
            {"selected_candidate_id": None, "forced_candidate_id": None},
            run_at,
            # 正常只说一次：闹钟一响判定就过期了。真被人提前叫醒、又撞上同一个
            # 判定，那是同一句话的复读，不该再往时间线上摞一行。
            quiet=self.store.last_event_detail(task["id"]) == detail,
        )

    # 一轮整理最多认领这么多条同目标目录的任务。每条要 2 次读（1 秒一次）加
    # 1 次改名（3 秒一次），批尾再加一次合并搬运和一次核对，25 条约 129 秒，
    # 对 acquire_next 的 180 秒租约还留着余量，也不至于让一个整季包把 worker
    # 独占十几分钟。
    ORGANIZE_BATCH_LIMIT = 25

    async def _organize(self, task: Dict[str, Any]) -> None:
        if not self._require_cloud_path(
            task, "targetDir", "organize", TaskState.PENDING_ORGANIZE
        ):
            return
        _, client = self._drive(task["cloud_drive_id"])
        batch = [task, *self._claim_organize_siblings(task)]
        # 攒着一起搬。同一批的任务不可能是同一集（pipeline_task 上有
        # (subscription_id, season, episode) 唯一索引），目标文件名两两不同，
        # 各自的去重比较互不干扰，可以对着同一份目录清单各自定案。
        deferred: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        unfinished = {member["id"] for member in batch[1:]}
        wait = timedelta(0)
        try:
            for member in batch:
                try:
                    result = await self._organize_one(
                        member, client, defer_move=len(batch) > 1,
                    )
                except (Pan115CircuitOpenError, Pan115CredentialError):
                    # 账号级的问题，剩下的做不下去，整批退回去等下一轮。
                    raise
                except Exception as exc:
                    if member is task:
                        raise
                    # 一条任务的业务失败不该拖垮整批，也不该记到 worker 当时
                    # 拿在手里的那条头上。
                    unfinished.discard(member["id"])
                    self._persist_task_failure(member, exc)
                    continue
                deferred.append((member, result))
            await self._flush_organize_moves(client, deferred)
            for member, result in deferred:
                self._finish_organize(member, result)
                unfinished.discard(member["id"])
        except Pan115CircuitOpenError as exc:
            # 闸已经落下来了，兄弟任务立刻回队只会一条条撞上去。
            wait = timedelta(seconds=exc.retry_after)
            raise
        finally:
            self._return_organize_siblings(unfinished, utcnow() + wait)

    def _return_organize_siblings(
        self, task_ids: Iterable[str], next_run_at: datetime
    ) -> None:
        """把这一批没走完的兄弟任务交回队列。"""
        for task_id in task_ids:
            if self.store.get_task(task_id)["state"] == TaskState.ORGANIZING.value:
                # 已经开工了：可能名字改完了、文件还没搬。放回待整理即可，
                # 重跑时改名是幂等的，冲突检查照旧重做一遍。
                self.store.transition(
                    task_id, TaskState.PENDING_ORGANIZE, "organize",
                    "本批整理未走完，稍后重新整理", next_run_at=next_run_at,
                )
            else:
                # 还没轮到它，什么都没发生过——只把租约还回去，别往时间线里
                # 写一行「什么都没发生」。
                self.store.release(task_id, next_run_at)

    def _claim_organize_siblings(self, task: Dict[str, Any]) -> List[Dict[str, Any]]:
        """租下同一个目标目录里其它等着整理的任务。

        115 的写请求之间要隔 3 秒。一集要一次改名加一次搬运，157 集的整季包
        光是这两步就是 16 分钟纯等待。改名合并不了（``files/edit`` 一次只收一个
        文件），搬运可以——同一个目标目录的一批文件一次 ``files/move`` 就够。
        """
        room = self.ORGANIZE_BATCH_LIMIT - 1
        try:
            target_folder = self._organize_target_folder(task)
        except Exception:
            # 连自己的目标目录都算不出来，就别去凑一批：这条任务照旧单独跑，
            # 真正的报错留给 organize_task_file 抛，文案和今天一模一样。
            return []
        siblings: List[Dict[str, Any]] = []
        # 目标目录得靠命名规则算，SQL 里筛不掉，所以多取一些候选再逐条比对。
        for row in self.store.pending_organize_siblings(
            task["id"], task["cloud_drive_id"], room * 2,
        ):
            if len(siblings) >= room:
                break
            try:
                if self._organize_target_folder(row) != target_folder:
                    continue
            except Exception:
                continue
            if self.store.claim_lease(row["id"], lease_seconds=180):
                siblings.append(self.store.get_task(row["id"]))
        return siblings

    def _organize_target_folder(self, task: Dict[str, Any]) -> str:
        """这条任务的文件将要落到哪个目录。纯本地计算，不碰 115。"""
        subscription = self._subscription(task["subscription_id"])
        source = CloudFile(
            task["cloud_file_id"], Path(task["cloud_path"] or "").name,
            task["cloud_path"] or "", 0, False,
        )
        return MediaNaming.build(
            source, task, self._category(subscription), self.config.targetDir,
            {
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": subscription.get("tmdb_id"),
            },
        )["targetFolder"]

    async def _flush_organize_moves(
        self, client: Any, deferred: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    ) -> None:
        """把这一批攒下的搬运合成一次请求，然后核对到底到没到位。

        115 的批量语义我没法在不发一次写请求的前提下证实，所以这里不假设它
        成功：搬完列一次目标目录，没到位的逐个用单文件 move 补上。猜错了会
        自愈，而不是悄悄把文件丢在临时目录里。
        """
        pending = [
            (result["pendingMove"], str(result["targetFolder"]))
            for _member, result in deferred if result.get("pendingMove")
        ]
        if not pending:
            return
        target_cid = pending[0][0]["targetCid"]
        target_folder = pending[0][1]
        fids = [item["fileId"] for item, _folder in pending]
        await client.move_file_ids(fids, target_cid)
        arrived = {item.id for item in await client.list(target_folder, strict=True)}
        stragglers = [fid for fid in fids if fid not in arrived]
        if not stragglers:
            return
        logger.warning(
            "115 批量搬运有 %d/%d 个文件没落到 %s，改为逐个搬运",
            len(stragglers), len(fids), target_folder,
        )
        for fid in stragglers:
            await client.move_file_id(fid, target_cid)

    async def _organize_one(
        self, task: Dict[str, Any], client: Any, *, defer_move: bool,
    ) -> Dict[str, Any]:
        self.store.transition(task["id"], TaskState.ORGANIZING, "organize", "开始整理本任务文件")
        subscription = self._subscription(task["subscription_id"])
        source = CloudFile(
            task["cloud_file_id"], Path(task["cloud_path"]).name, task["cloud_path"], 0, False,
            pickcode=task.get("pickcode"),
        )
        category = self._category(subscription)
        # Naming uses subscription release metadata in addition to the
        # persistent task fields.  It is local data only; no external lookup
        # is performed during整理.
        result = await self.organizer.organize_task_file(
            client,
            source,
            task,
            category,
            self.config.targetDir,
            metadata={
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": subscription.get("tmdb_id"),
            },
            rule=self.config.organizeDedupeRule,
            defer_move=defer_move,
        )
        move = result.get("pendingMove")
        if move:
            # 立一条不变量：任务的 cloud_path 永远指着文件此刻真实的位置和名字。
            # 攒批把「改完名」和「搬过去」之间的空档拉开了，中途崩一次，重跑时
            # 手里的旧名字就对不上盘里的文件了。
            self.store.set_fields(task["id"], cloud_path=move["currentPath"])
        return result

    def _finish_organize(self, task: Dict[str, Any], result: Dict[str, Any]) -> None:
        removed = list(result.get("removed") or [])
        self._remove_local_strm(removed)
        payload: Dict[str, Any] = {"cloud_path": result["cloudPath"], "attempt_count": 0}
        # When the copy already in the library wins the comparison the
        # task carries on with that file, so every later stage -- STRM, Emby --
        # has to be pointed at it rather than at the one just deleted.
        if result.get("cloudFileId"):
            payload["cloud_file_id"] = result["cloudFileId"]
        if result.get("pickcode"):
            payload["pickcode"] = result["pickcode"]
        # 去重是不可见的删除：等人看到这条事件时，输掉的文件已经在回收站里了。
        # 所以事件不能只说「谁赢了」，还要把两边的文件名、画质轴、体积和决定
        # 胜负的那一条都写下来——事后复盘只有这一份材料。
        basis = "画质" if self.config.organizeDedupeRule == "quality" else "体积"
        if result.get("keptExisting"):
            headline = f"媒体库已有同集的{basis}不低于本次文件，已保留原文件、删除本次转存件"
        elif removed:
            headline = f"本次文件{basis}更好，已替换媒体库中的同集文件（{len(removed)} 个）"
        else:
            headline = "115 文件已按标准目录整理"
        message = "\n".join([headline, *decision_lines(result.get("decision"))])
        self.store.transition(
            task["id"], TaskState.PENDING_STRM, "organize", message, payload, utcnow(),
        )

    def _remove_local_strm(self, cloud_paths: Sequence[str]) -> None:
        """Drop the .strm files that pointed at cloud files we just deleted.

        Leaving them behind would show the episode twice in Emby, with the
        older entry no longer playable -- the exact duplicate the
        comparison exists to prevent.  Paths outside the media root (the
        transfer folder, for one) never had a .strm and are skipped.
        """
        target_root = "/" + self.config.targetDir.strip("/")
        local_root = Path(self.config.localMediaRoot).resolve()
        for cloud_path in cloud_paths:
            if not cloud_path.startswith(target_root + "/"):
                continue
            relative = cloud_path[len(target_root):].lstrip("/")
            local_path = (Path(self.config.localMediaRoot) / relative).with_suffix(".strm")
            if local_root not in local_path.resolve().parents:
                continue
            if local_path.exists():
                logger.info("整理去重：删除失效 STRM %s", local_path)
            local_path.unlink(missing_ok=True)
            # The scraper names each episode NFO after its .strm, so a
            # replacement -- which arrives under a new name -- would otherwise
            # leave the old NFO behind, describing a file that is gone.
            local_path.with_suffix(".nfo").unlink(missing_ok=True)

    async def _generate_strm(self, task: Dict[str, Any]) -> None:
        if not self._require_cloud_path(
            task, "targetDir", "strm", TaskState.PENDING_STRM
        ):
            return
        self.store.transition(task["id"], TaskState.GENERATING_STRM, "strm", "开始原子生成 STRM")
        target_root = "/" + self.config.targetDir.strip("/")
        cloud_path = task["cloud_path"]
        if not cloud_path.startswith(target_root + "/"):
            raise ValueError("云端路径不在配置的媒体根目录内")
        relative = cloud_path[len(target_root):].lstrip("/")
        local_path = (Path(self.config.localMediaRoot) / relative).with_suffix(".strm")
        local_root = Path(self.config.localMediaRoot).resolve()
        if local_root not in local_path.resolve().parents:
            raise ValueError("STRM 目标路径越界")
        content = build_strm_url(
            self.config.redirectBaseURL, cloud_path,
            task.get("pickcode") or "", task["cloud_drive_id"],
        )
        atomic_write_text(local_path, content)
        self._enqueue_metadata_scrape(task, local_path)
        self.store.transition(
            task["id"], TaskState.PENDING_EMBY, "strm", "STRM 已安全写入 NAS",
            # Confirmation compares this against the snapshot's synced_at: a
            # library observed before the file existed cannot vouch for it.
            {
                "local_strm_path": str(local_path), "strm_written_at": iso(),
                "attempt_count": 0,
            },
            utcnow(),
        )

    def _enqueue_metadata_scrape(self, task: Dict[str, Any], local_path: Path) -> None:
        """Queue the sidecar NFO and artwork for the folder this STRM landed in.

        Scraping is deliberately not done inline: it is two network calls plus
        an image download, and none of it should be able to hold up — or fail —
        an ingest whose file is already on disk.  The job center deduplicates
        by TMDB id, so an entire season enqueues one job, not one per episode.
        """
        tmdb_id = task.get("tmdb_id")
        if not self.job_center or not self.tmdb or not tmdb_id:
            return
        is_movie = task["media_kind"] == "movie"
        # Movie:  <root>/<category>/<title (year) {tmdb-id}>/file.strm
        # Series: <root>/<category>/<title (year) {tmdb-id}>/Season N/file.strm
        media_dir = local_path.parent if is_movie else local_path.parent.parent
        try:
            self.job_center.enqueue_metadata_scrape(
                tmdb_id=int(tmdb_id), kind="movie" if is_movie else "tv",
                media_dir=str(media_dir), source="pipeline",
            )
        except Exception:
            logger.exception("Enqueuing metadata scrape for %s failed", media_dir)

    async def _request_emby(self, task: Dict[str, Any]) -> None:
        subscription = self._subscription(task["subscription_id"])
        category = self._category(subscription)
        mappings = [item for item in self.snapshots.mappings() if item["category"] == category]
        if not mappings:
            self.store.fail(task["id"], "emby", "library_mapping_missing", f"未配置 {category} 的 Emby 媒体库映射", True, TaskState.PENDING_EMBY)
            return
        mapping = mappings[0]
        await self.library_sync.refresh(mapping["server_id"], mapping["library_id"])
        self.store.transition(
            task["id"], TaskState.AWAITING_EMBY, "emby", "已刷新 Emby 媒体库，等待识别",
            {"media_server_id": mapping["server_id"], "media_library_id": mapping["library_id"], "attempt_count": 0},
            utcnow() + timedelta(seconds=_EMBY_FIRST_POLL_SECONDS),
        )

    def _emby_snapshot_candidates(self, task: Dict[str, Any]) -> Sequence[Any]:
        if task["media_kind"] == "movie":
            return self.conn.execute(
                """SELECT emby_item_id, path, synced_at FROM emby_media_snapshot
                   WHERE tmdb_id = ? AND kind = 'movie'""",
                (int(task["tmdb_id"]),),
            ).fetchall()
        return self.conn.execute(
            """SELECT emby_item_id, path, synced_at FROM emby_episode_snapshot
               WHERE tmdb_id = ? AND season = ? AND episode = ?""",
            (int(task["tmdb_id"]), int(task["season"]), int(task["episode"])),
        ).fetchall()

    def _confirmed_by_snapshot(self, task: Dict[str, Any]) -> bool:
        found = self._snapshot_evidence(task, self._emby_snapshot_candidates(task))
        if not found:
            return False
        self.store.transition(
            task["id"], TaskState.COMPLETED, "emby", "Emby 已确认入库",
            {"emby_item_id": found.get("emby_item_id")},
        )
        return True

    async def _confirm_emby(self, task: Dict[str, Any]) -> None:
        # 先问 Emby 本人。快照是缓存，只有 sync_all 才会变，而 sync_all 一轮
        # 要 74 次请求，所以它排得很稀——确认因此被压在 240 秒的地板上，哪怕
        # Emby 两秒前就把这一集索引好了。直查一季只要 1 次请求。
        outcome = await self._confirm_by_emby_probe(task)
        if outcome == "confirmed":
            return
        attempts = int(task.get("attempt_count") or 0) + 1
        if outcome is None:
            # 直查不可用（电影，或这一季在快照里还没有 season_item_id），只能
            # 走快照那条老路。
            if self._confirmed_by_snapshot(task):
                return
            if attempts in _EMBY_STUB_SYNC_ATTEMPTS:
                # A repaired item only reaches the snapshot on the next library
                # sync, and the scheduled one is far too infrequent to unblock a
                # waiting task.  sync_all coalesces a burst of episodes into one.
                await self.library_sync.sync_all()
                # 同步刚把快照写新，当场再看一眼。少了这一句，这一轮取回来的新数据
                # 要白放 60 秒才有人读：正式环境上量过一次，快照 11:10:51 就已经写
                # 进了那一集，任务却等到 11:11:52 的下一轮才确认。
                if self._confirmed_by_snapshot(task):
                    return
            elif attempts in _EMBY_RESCAN_ATTEMPTS:
                # 一集都没看见，多半是那次被合并掉的扫描早于 STRM 落盘。补一次，
                # 补的这次同样会被合并，所以一批里只真发一遍。
                await self._rescan_emby_library(task)
        if attempts >= _EMBY_MAX_ATTEMPTS:
            self.store.fail(task["id"], "emby", "emby_timeout", "Emby 20 分钟内未识别新 STRM", True, TaskState.PENDING_EMBY)
            return
        delay = (
            _EMBY_REPAIR_POLL_SECONDS if outcome == "repaired" else _EMBY_POLL_SECONDS
        )
        self.store.set_fields(
            task["id"], attempt_count=attempts, lease_until=None,
            next_run_at=iso(utcnow() + timedelta(seconds=delay)),
        )

    async def _confirm_by_emby_probe(self, task: Dict[str, Any]) -> Optional[str]:
        """直接问 Emby 这一集在不在，不经过快照。

        回 ``"confirmed"``（当场认完）、``"repaired"``（找到了但没有集号，已经
        要求 Emby 重读）、或 ``None``（这条路走不通，交给快照那条回落）。

        判据和 ``_snapshot_evidence`` 是同一条：Emby 报的是宿主机路径，只有文
        件名可比；集号还得真的等于本任务这一集，免得把同一季的另一集认成自己。
        """

        local_path = str(task.get("local_strm_path") or "").strip()
        if not local_path:
            return None
        episodes = await self._emby_season_items(task)
        if episodes is None:
            return None
        item = self._emby_item_for_strm(episodes, local_path)
        if item is None:
            return None
        index = item.sort_meta.get("IndexNumber")
        if not index:
            await self._refresh_emby_item(task, item)
            return "repaired"
        try:
            numbered = int(index)
        except (TypeError, ValueError):
            return None
        if numbered != int(task["episode"]):
            # Emby 把这个文件挂在了别的集号上。快照那条路会因为 basename 对不
            # 上而拦住它，这里也不能认。
            return None
        self.store.transition(
            task["id"], TaskState.COMPLETED, "emby", "Emby 已确认入库",
            {"emby_item_id": item.id},
        )
        return "confirmed"

    async def _emby_season_items(self, task: Dict[str, Any]) -> Optional[List[Any]]:
        """列出这一季在 Emby 里的所有集；这一季无从定位时回 ``None``。

        整季转存会让一批集在同一分钟里各查一次同一个季，所以结果按季记忆 10 秒。
        """

        server_id = str(task.get("media_server_id") or "").strip()
        if not server_id or task.get("media_kind") == "movie":
            return None
        row = self.conn.execute(
            """SELECT season_item_id FROM emby_episode_snapshot
                WHERE tmdb_id = ? AND season = ? AND season_item_id IS NOT NULL
                LIMIT 1""",
            (int(task["tmdb_id"]), int(task["season"])),
        ).fetchone()
        if not row:
            # Nothing of this season is in Emby yet, so there is no season to
            # look inside; the snapshot path is all that is left.
            return None
        key = (server_id, str(row["season_item_id"]))
        now = time.monotonic()
        for stale, (seen_at, _) in list(self._season_probe_cache.items()):
            if now - seen_at >= _EMBY_PROBE_CACHE_SECONDS:
                self._season_probe_cache.pop(stale, None)
        cached = self._season_probe_cache.get(key)
        if cached is not None:
            return cached[1]
        try:
            episodes = await self.library_sync.season_episodes(*key)
        except Exception:
            logger.exception("Listing Emby season %s failed", key[1])
            return None
        self._season_probe_cache[key] = (now, episodes)
        return episodes

    @staticmethod
    def _emby_item_for_strm(episodes: Sequence[Any], local_path: str) -> Optional[Any]:
        """这一季里承载本任务 STRM 的那个 item。

        只有文件名可比：Emby 报的是宿主机看到的路径，我们是在容器里写的。
        """

        target = Path(local_path).name
        for episode in episodes:
            if Path(str(getattr(episode, "path", "") or "")).name == target:
                return episode
        return None

    async def _refresh_emby_item(self, task: Dict[str, Any], item: Any) -> None:
        server_id = str(task.get("media_server_id") or "").strip()
        logger.info(
            "Emby item %s holds %s without an episode number; refreshing it",
            item.id, Path(str(task.get("local_strm_path") or "")).name,
        )
        try:
            await self.library_sync.refresh(
                server_id, item.id, metadata_mode="FullRefresh",
            )
        except Exception:
            logger.exception("Refreshing Emby item %s failed", item.id)

    async def _rescan_emby_library(self, task: Dict[str, Any]) -> None:
        server_id = str(task.get("media_server_id") or "").strip()
        library_id = str(task.get("media_library_id") or "").strip()
        if not server_id or not library_id:
            return
        try:
            await self.library_sync.refresh(server_id, library_id)
        except Exception:
            logger.exception("Rescanning Emby library %s failed", library_id)

    def _snapshot_evidence(
        self, task: Dict[str, Any], candidates: Sequence[Any],
    ) -> Optional[Dict[str, Any]]:
        """Pick the snapshot row that actually vouches for this task's STRM.

        A row saying the episode exists is not the same as a row saying *this
        file* exists.  Two things have to hold before it counts as proof:

        * it must have been observed after the task wrote its STRM.  A row from
          an earlier sync describes the library as it was before the file
          existed -- that is how one E187 task completed against a snapshot
          six hours older than its own file, naming an item Emby had since
          deleted;
        * it must name the file the task wrote.  Emby may already serve another
          release of the same episode, in which case the task's STRM was never
          read.  Only the base name is comparable: Emby reports the path as the
          *host* sees it, and we wrote it from inside the container.

        Either test is skipped when the data it needs is missing rather than
        failing shut, so tasks that were already in flight when these columns
        arrived still confirm the way they used to.
        """

        written_at = str(task.get("strm_written_at") or "").strip()
        wanted = Path(str(task.get("local_strm_path") or "").strip()).name
        fallback: Optional[Dict[str, Any]] = None
        for row in candidates:
            candidate = dict(row)
            fallback = fallback or candidate
            synced_at = str(candidate.get("synced_at") or "").strip()
            if written_at and synced_at and synced_at < written_at:
                continue
            path = str(candidate.get("path") or "").strip()
            if wanted and path and Path(path).name != wanted:
                continue
            return candidate
        if written_at or wanted:
            return None
        return fallback

    async def _repair_emby_stub(self, task: Dict[str, Any]) -> None:
        """Renumber an episode Emby imported without a season/episode number.

        A freshly written ``.strm`` regularly lands as an Episode item whose
        IndexNumber is empty, because Emby indexed the file before it resolved
        the name.  ``library_sync`` drops such an item, so the task can never
        confirm and the next reconcile files the very same episode again --
        that is where duplicate tasks come from.  A ``FullRefresh`` aimed at
        that one item restores the numbering in seconds; ``Default`` does not,
        and a library-wide FullRefresh would be far too heavy.
        """
        local_path = str(task.get("local_strm_path") or "").strip()
        if not local_path or not str(task.get("media_server_id") or "").strip():
            return
        episodes = await self._emby_season_items(task)
        if episodes is None:
            return
        item = self._emby_item_for_strm(episodes, local_path)
        if item is None or item.sort_meta.get("IndexNumber"):
            return
        await self._refresh_emby_item(task, item)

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
            task["id"], stage, f"{field}_not_configured",
            f"未选择 {label}，请在系统设置中选择后手动重试",
            True, resume_state,
        )
        return False

    @staticmethod
    def _observed_season_pack(
        task: Dict[str, Any], files: Sequence[Dict[str, Any]]
    ) -> Optional[Tuple[int, List[int]]]:
        """包里的文件自称第几季——众口一词、且不是本任务那一季，才算数。

        判据本身在 ``domain.observed_season_from_files``：存量那批已经失败的
        任务要靠迁移补记同一件事，两边不能各判各的。
        """

        return observed_season_from_files(files, int(task["season"] or 0))

    def _season_is_guessed_here(
        self, task: Dict[str, Any], candidate: Dict[str, Any],
    ) -> bool:
        """本任务这部剧那一段的季号，是不是系统填出来的。

        资源那一列 ``season_guessed`` 按段取或，说的是「这条标题里有没有任何一段
        的季号是造出来的」。``一念永恒S03E59+遮天119`` 因此整条存疑——可存疑的是
        遮天，一念永恒那段白纸黑字写着 S03。闸问的是「我要转的这一段可不可信」，
        拿整条的答案来回答，就会对着一个写得清清楚楚的季号举闸。

        认不出是哪一段（标题为空、或没有一段叫得出这部剧的名字）就退回整条的
        答案：看不清的时候多读一页文件名，比默认可信便宜得多。
        """

        if not candidate.get("season_guessed"):
            return False
        title = str(candidate.get("title") or "")
        if not title:
            return True
        try:
            titles = self._titles(self._subscription(task["subscription_id"]))
        except KeyError:
            return True
        mine = [
            work for work in parse_resource_structure(title).works
            if work.title and names_work(work.title, titles)
        ]
        if not mine:
            return True
        return any(work.season_guessed for work in mine)

    async def _season_reads_right(
        self,
        task: Dict[str, Any],
        candidate: Dict[str, Any],
        client: Pan115Client,
    ) -> bool:
        """转存前先看一眼包里的文件名——别拿猜出来的季号去换 8 GB。

        标题只写「一念永恒（第9集）」时，解析层读不出季号，兜底当成第 1 季。
        发布组按自己的编号切包时这个兜底就是错的，而且实测**三次全错**：换回
        来的是第 3 季的片子，任务失败，文件留在 115 上没人认领。

        但包里的文件名往往写着 ``S03E09``，转存**前**就看得见——``share/snap``
        读回来的行既带 id 也带名字，只是转存那条路只要了 id。这里把被扔掉的
        那半捡回来，问一句「这个包自称第几季」：答得上来就按它的答案办，答不
        上来就停下来问人。整件事的分寸在于最后半句——``episode_span`` 在名字
        没写季号时返回 ``None`` 而不是 1，这里原样保留那个「不知道」。

        返回 ``True`` 表示可以接着转；``False`` 表示这条任务已经被送去别处了，
        调用方直接收手。
        """

        titles = self._titles(self._subscription(task["subscription_id"]))
        try:
            names = await client.share_root_names(candidate["transfer_url"])
        except (
            Pan115AccessCodeError,
            Pan115ShareInvalidError,
            Pan115ShareUncertainError,
        ) as exc:
            # 读不出来不等于「可以转」。这条资源的坐标本来就是编的，唯一能推翻
            # 它的证据又读不到，那就没有任何理由接着往下走。
            self._park_guessed_season(task, f"也读不到分享里的文件名（{exc}）")
            return False
        coverage, why = coverage_from_names(names, titles)
        if coverage is None:
            self._park_guessed_season(task, why)
            return False
        season = int(coverage["season"])
        episodes = [int(value) for value in coverage["episodes"]]
        # 包自称的是发布组坐标，任务要的是 TMDB 坐标。**解析完当场翻**，往下就
        # 只剩一套编号在比。原坐标保留成另一读——两套编号本来就一致的剧没有对照，
        # 那就是它自己。
        aliases = self._applied_aliases(task)
        translated: Dict[int, List[int]] = {}
        covered = {(season, episode) for episode in episodes}
        for episode in episodes:
            mapped = translate(aliases, season, episode)
            if mapped:
                covered.add(mapped)
                translated.setdefault(mapped[0], []).append(mapped[1])
        if (int(task["season"] or 0), int(task["episode"] or 0)) in covered:
            return True
        # 翻过之后写的是本剧的坐标，人一眼看得懂「资源方第 3 季」到底是哪几集。
        # 走到这儿说明翻出来的那几集里没有任务要的那一集，所以这句话是有用的。
        reads_as = "、".join(
            season_line(mapped_season, numbers)
            for mapped_season, numbers in sorted(translated.items())
        )
        detail = (
            f"转存前读到包里是第 {season} 季（{season_line(season, episodes)}）"
            + (f"，按已生效的对照相当于 {reads_as}" if reads_as else "")
            + f"，本任务要第 {int(task['season'] or 0)} 季"
            f"第 {int(task['episode'] or 0)} 集"
        )
        # 这是不花钱就能拿到真实季号的唯一时机。写回资源库，② 下一轮重新分类
        # 就会把这条资源送去它真正该去的那几集——而不是等下一个任务再撞一次。
        share_hash = candidate.get("share_hash") or (
            resource_share_hash(candidate["url"]) if candidate.get("url") else None
        )
        recorded = False
        if share_hash:
            try:
                recorded = self.resources.record_observed_season(
                    str(share_hash), {season: episodes}, detail,
                    source="share_names",
                )
            except Exception:
                logger.exception("转存前回写资源实际季号失败：%s", task["id"])
        if recorded:
            # 资源库已经改对了，重新检索不会再选中它。这不是失败——它正是这道
            # 检查该有的样子：一个字节都没花就避开了一次错转存。
            self.store.transition(
                task["id"], TaskState.PENDING_SEARCH, "transfer",
                f"{detail}。没有转存，已把真实季号记回资源库，重新检索会避开它",
            )
        else:
            # 写不回去，重新检索就还会选中同一条——那是一个转不完的圈。停下来。
            self.store.fail(
                task["id"], "transfer", "season_mismatch",
                f"{detail}。没有转存；真实季号没能记回资源库，"
                f"请在这里指定一条，或去「更多 → 剧集映射」把编号对上",
                True, TaskState.PENDING_SEARCH,
            )
        return False

    def _park_guessed_season(self, task: Dict[str, Any], why: str) -> None:
        """季号信不过，又问不出答案——交给人，别把 8 GB 押在猜出来的坐标上。

        走 ``fail`` 而不是直接转去待选源：待转存只通向重搜、转存中、失败和取消
        四个去处（``TRANSITIONS``）。恢复态给「待搜索」——「待选源」从失败那一格
        也到不了，写进去只会让人点重试时收到一个 ``ValueError``。

        真正的出路不在重试上：在这一集里指定一条别的资源，从失败直接落到待转存
        （``PipelineStore`` 手动指定那条路），不必先经过待选源。重试则是「资源库
        后来变了没有」的那一问——别名补上了，同一条候选下一轮就读得通了。
        """

        self.store.fail(
            task["id"], "transfer", "season_unknown",
            f"这条资源的标题里没写第几季，{why}，"
            f"所以没有转存——不确定是哪一季就转，换回来的很可能不是这一集。"
            f"可以在这一集里指定一条别的资源，或去「更多 → 剧集映射」把编号对上",
            True, TaskState.PENDING_SEARCH,
        )

    def _applied_aliases(self, task: Dict[str, Any]) -> Dict[int, List[Dict[str, Any]]]:
        """这部剧已生效的对照。文件名解析出发布组坐标之后，就地翻成 TMDB 那套。"""

        tmdb_id = task.get("tmdb_id")
        if not tmdb_id:
            return {}
        return self.season_aliases.applied_map(int(tmdb_id))

    def _alias_coordinates(self, task: Dict[str, Any]) -> List[Tuple[int, int]]:
        """这一集在发布组那边可能写成什么样——没有已应用的对照时是空的。

        反着翻只剩两个调用点，两个都不是「这个文件是哪一集」那类问题：

        * ``_observed_wrong_season`` 问的是「资源方第 3 季这个**季号**对本剧算不算
          一个说得通的别名」。逐集正向翻会把「标着第 3 季、只是没装到你要那一集」
          的包判成错季写回资源库——那正是把好资源改坏。
        * ``_select_discovered_file`` 用的是 ``EpisodeFileMatcher.score``，它是把目标
          季集拼进正则去搜的**模糊打分器**，不是解析器。平铺分享里文件名可能只剩
          ``182 4K.mp4``，解析器读不出来，它还能给 65 分。

        其余地方（转存前那道闸、补集扫描）都已经改成解析完当场正向翻。
        """

        tmdb_id = task.get("tmdb_id")
        if not tmdb_id:
            return []
        return untranslate(
            self.season_aliases.applied_map(int(tmdb_id)),
            int(task["season"] or 0), int(task["episode"] or 0),
        )

    def _observed_wrong_season(
        self, task: Dict[str, Any], files: Sequence[Dict[str, Any]]
    ) -> Optional[Tuple[int, List[int]]]:
        """包里是第 3 季、任务要第 1 季——这不一定是错季。

        发布组的第 3 季就是 TMDB 第 1 季的第 107 集起。已经被人应用过的对照在
        这里挡一道：说得通的季号差别不该被写回资源库，那是把好资源改坏。

        这里比的是**季号**，不比集号——所以它反着翻，不像转存前那道闸那样正向。
        问的是「资源方第 3 季这个季号对本剧算不算说得通」，而不是「这个包里有没有
        我要的那一集」。逐集正向翻会把「标着第 3 季、只是没装到第 155 集」的包判成
        错季，把「第 3 季」写回一条本来正确的资源上——正是上面那句要防的事。
        """

        observed = self._observed_season_pack(task, files)
        if not observed:
            return None
        if any(season == observed[0] for season, _ in self._alias_coordinates(task)):
            return None
        return observed

    def _select_discovered_file(
        self,
        task: Dict[str, Any],
        files: Sequence[Dict[str, Any]],
        transfer: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        videos = [item for item in files if Path(item["name"]).suffix.lower() in VIDEO_EXTENSIONS]
        titles = self._titles(self._subscription(task["subscription_id"]))
        if task["media_kind"] == "movie":
            matched = [
                item for item in videos
                if self._names_the_movie(
                    item.get("path") or item["name"], titles,
                    str((transfer or {}).get("target_dir") or ""),
                )
            ]
            if matched:
                return max(matched, key=lambda item: int(item.get("size") or 0))
            return max(videos, key=lambda item: int(item.get("size") or 0)) if len(videos) == 1 else None

        # 集号一个人当不了判据。两部剧同一天更新到同一集，两个文件就会以同样
        # 的分数并列——不会选错，但会双双出局，任务卡在「未找到匹配文件」。剧
        # 名写在文件名、上级或上上级目录名、以及这次转存自己那层目录名里的，
        # 先把不是这部剧的文件排掉。
        #
        # 只是剧名并不总在场：老的转存收在共用临时根下，一份平铺的分享摊进去
        # 就成了 "182 4K.mp4"，剧名和季号一个字都不剩。一个字都没提到剧名的文
        # 件仍旧只能靠集号说话——但写着「别人」剧名的不行，那是另一部订阅的下
        # 载，集号对上也不是这一集。
        target_dir = str((transfer or {}).get("target_dir") or "")
        named = [
            item for item in videos
            if self._path_names_series(
                item.get("path") or item["name"], titles, target_dir
            )
        ]
        if not named:
            others = [
                title
                for other in self.subscription_repo.fetch_all(include_archived=True)
                if other["id"] != task["subscription_id"]
                for title in self._titles(other)
            ]
            named = [
                item for item in videos
                if not self._path_names_series(item.get("path") or item["name"], others)
            ]

        # 发布组按自己的编号命名：任务要的是 TMDB 的 S01E107，包里写的是
        # ``一念永恒.S03E01.mkv``。已经被人应用过的对照在这里反着用一次，把任务
        # 的坐标翻回发布组可能写成的样子，逐个打分取最高。没有对照就只有原坐标
        # 一个，跟以前一模一样。
        coordinates = [(int(task["season"]), int(task["episode"]))]
        coordinates.extend(self._alias_coordinates(task))
        ranked = []
        for item in named:
            value = item.get("path") or item["name"]
            score = max(
                EpisodeFileMatcher.score(value, season, episode)
                for season, episode in coordinates
            )
            if score:
                ranked.append((score, item))
        if ranked:
            best = max(score for score, _ in ranked)
            winners = [item for score, item in ranked if score == best]
            if len(winners) > 1:
                # 目录替文件作证，是因为平铺的分享会把剧名从文件名里洗掉。可它
                # 替目录里的每一个文件作证——混进来一集别人的、集号又刚好撞上，
                # 两个文件就并列，谁也选不出来，任务卡在「未找到匹配文件」。
                #
                # 文件名自己报出剧名的那个更可信：目录只说得清「在哪」，文件名
                # 说的是「是什么」。只用来拆并列，不参与前面的筛选——名字里一个
                # 字都没剩的平铺分享仍旧只能靠目录和集号说话。
                self_named = [
                    item for item in winners
                    if CandidateMatcher.title_matched(
                        Path(item.get("path") or item["name"]).name, titles
                    )
                ]
                if len(self_named) == 1:
                    winners = self_named
            if len(winners) == 1:
                return winners[0]
        return self._file_the_link_declares(transfer, videos)

    @staticmethod
    def _names_the_movie(path: str, titles: Sequence[str], root: str = "") -> bool:
        """片名有没有写在文件名、或分享自己的目录名里——我们造的那层不算数。

        剧集那边的 ``_path_names_series`` 特意把本次转存的根目录也算作证据，
        因为平铺的分享会把剧名从文件名里洗光。电影这边的毛病恰恰相反：转存收进
        ``/MediaTemp/八仙！ (2026) {tmdb-1633056}/``，而这层目录是我们自己按订阅
        拼出来的（见 ``_transfer_target_dir``）。把整条路径喂给
        ``CandidateMatcher.evaluate``，片名于是永远匹配——分享里装的是
        ``遮天.2023.S01E179.mp4`` 也照样算「高可信」，转存回来直接当电影入库。

        所以先把根目录那一层整个剔掉，再从剩下的路径里取文件名和它上面两层。
        分享自带的目录名仍旧作数：那是别人写的，不是我们写的。
        """

        value = str(path)
        base = str(root or "").rstrip("/")
        relative = (
            value[len(base) + 1:] if base and value.startswith(base + "/") else value
        )
        parts = [part for part in relative.split("/") if part][-3:]
        return any(CandidateMatcher.title_matched(part, titles) for part in parts)

    @staticmethod
    def _path_names_series(path: str, titles: Sequence[str], root: str = "") -> bool:
        """Whether the file name, its directory or its parent names the series.

        Only those three: anything higher up is the temp root or the drive, and
        a series name found there says nothing about this particular file.

        ``root`` is the directory this receive was given.  We name that one
        after the subscription ourselves (see ``_transfer_target_dir``), so for
        a file that really sits inside it the name counts too -- a share's own
        folders can otherwise bury the file deep enough to push our directory
        out of the three above.  Files elsewhere are not covered by it.
        """

        value = str(path)
        parts = [part for part in value.split("/") if part][-3:]
        base = str(root or "").rstrip("/")
        if base and value.startswith(base + "/"):
            parts.append(base.rsplit("/", 1)[-1])
        return any(CandidateMatcher.title_matched(part, titles) for part in parts)

    @staticmethod
    def _file_the_link_declares(
        transfer: Optional[Dict[str, Any]], videos: Sequence[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Return the one file an offline link declared, found by its size.

        115 strips the spaces out of a filename it downloads offline, so a link
        named "183 4K.mp4" lands as "1834K.mp4" and the episode the name used to
        carry is gone.  The link declares the exact byte size of the single file
        it stands for, and the rename cannot touch that; when exactly one video
        in the directory has that size, it is the file the task asked for.

        A share is excluded: it names a whole pack rather than one file, so a
        size read from it would not stand for this episode.
        """

        if not transfer or transfer.get("transfer_type") == "share":
            return None
        size = download_link_size(str(transfer.get("url") or ""))
        if not size:
            return None
        matches = [item for item in videos if int(item.get("size") or 0) == size]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _file_sizes(files: Sequence[Dict[str, Any]]) -> List[Tuple[str, int]]:
        return sorted((str(item["id"]), int(item.get("size") or 0)) for item in files)

    def _subscription(self, subscription_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM subscription WHERE id = ?", (subscription_id,)).fetchone()
        if not row:
            raise KeyError(subscription_id)
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        return result

    @staticmethod
    def _titles(subscription: Dict[str, Any]) -> List[str]:
        values = [subscription.get("title"), subscription.get("original_title")]
        values.extend(str(subscription.get("aliases") or "").replace("，", ",").split(","))
        return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))

    @staticmethod
    def _category(subscription: Dict[str, Any]) -> str:
        category = subscription.get("category")
        if category in {"电影", "剧集", "动漫", "综艺"}:
            return category
        return "电影" if subscription.get("kind") == "movie" else "剧集"

    def _transfer_target_dir(self, task: Dict[str, Any]) -> str:
        """Where this task's receive lands: one directory per series.

        115 hands a flat share straight into whatever directory it was told to
        receive into, so a single shared temp root mixes every subscription's
        downloads together -- two shows updating to the same episode number on
        the same day produce two files nothing can tell apart.  Receiving into
        「标题 (年份) {tmdb-ID}」 -- the same name the media library uses -- keeps
        each subscription's files to itself, and puts the series name on the
        path even when the share itself carries neither title nor season.

        The directory is part of the transfer record and of the key that finds
        an existing receive, so it has to be derived the same way everywhere.
        A title too broken to make a safe directory name falls back to the
        shared root rather than failing the transfer.
        """

        root = str(self.config.tempDir or "").strip().rstrip("/")
        try:
            subscription = self._subscription(task["subscription_id"])
        except KeyError:
            return root
        try:
            identity = identity_title(task, {
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": subscription.get("tmdb_id"),
            })
        except ValueError:
            return root
        return f"{root}/{identity}"

    def unmatched_transfer_files(self, task_id: str) -> List[Dict[str, Any]]:
        """这次转存回来的视频文件，给人指认用。

        自动比对已经说过「一个也对不上」了，所以这里不再筛：整包的视频文件原样
        列出来，人看得见文件名和体积才判断得了。按体积从大到小排——正片通常是
        最大的那个，花絮和预告排在后面。
        """

        task = self.store.get_task(task_id)
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            return []
        transfer = self.store.get_transfer(transfer_id)
        files: List[Dict[str, Any]] = [
            {
                "fileId": str(item.get("id") or ""),
                "name": Path(item.get("path") or item.get("name") or "").name,
                "size": int(item.get("size") or 0),
            }
            for item in (transfer.get("discovered_files") or [])
            if str(item.get("id") or "")
            and Path(item.get("name") or "").suffix.lower() in VIDEO_EXTENSIONS
        ]
        files.sort(key=lambda item: int(item["size"]), reverse=True)
        return files

    def confirm_transfer_file(self, task_id: str, file_id: str) -> Dict[str, Any]:
        """人指认包里的哪个文件就是这一集，任务从这里接着走整理。

        比对拦下来的东西只能由人放行，而放行必须落到**具体某个文件**上——
        「这个包是对的」不是一个能执行的答案，整理要的是一个 115 文件 ID。
        文件必须出现在本次转存自己记下的清单里：那份清单是 115 回给我们的，
        不是请求里带来的，所以指认改不了「转存收到了什么」，只能在其中挑一个。

        入库的名字不受这次指认影响——``organize_task_file`` 一直按**任务**的
        季集重命名，发布组把文件叫 ``S03E01`` 也照样落成 ``S01E107``。
        """

        task = self.store.get_task(task_id)
        if (
            task["state"] != TaskState.FAILED.value
            or task.get("failure_code") != "file_not_matched"
        ):
            raise ValueError("这一集现在不需要指认文件")
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            raise ValueError("这一集没有转存记录可以指认")
        transfer = self.store.get_transfer(transfer_id)
        chosen = next(
            (
                item for item in (transfer.get("discovered_files") or [])
                if str(item.get("id") or "") == str(file_id)
                and Path(item.get("name") or "").suffix.lower() in VIDEO_EXTENSIONS
            ),
            None,
        )
        if chosen is None:
            raise ValueError("这个文件不在本次转存回来的视频文件里")
        name = Path(chosen.get("path") or chosen["name"]).name
        target = (
            season_line(int(task["season"] or 0), [int(task["episode"] or 0)])
            if task["media_kind"] == "tv" else "影片"
        )
        return self.store.transition(
            task["id"], TaskState.PENDING_ORGANIZE, "transfer",
            f"人工指认「{name}」就是本集，按 {target} 入库"[:200],
            {
                "cloud_file_id": chosen["id"],
                "pickcode": chosen.get("pickcode"),
                "cloud_path": chosen["path"],
                "attempt_count": 0,
                "failure_stage": None,
                "failure_code": None,
                "failure_detail": None,
                "retryable": 0,
            },
            utcnow(),
        )

    def manual_pack_gaps(self, subscription_id: str) -> List[Dict[str, Any]]:
        """The episodes a hand-pasted pack is allowed to fill.

        Only 等待资源 counts.  An episode further down the pipeline already has
        a source and a receive of its own, and an episode the pack carries but
        no task asks for has nowhere to land -- 115 would hand us a file the
        organizer never looks at.
        """

        subscription = self._subscription(subscription_id)
        titles = {
            (int(episode["season"]), int(episode["episode"])): episode.get("title")
            for episode in self.snapshots.cached_episodes(int(subscription["tmdb_id"]))
        } if subscription.get("kind") == "tv" else {}
        tasks = self.store.list_tasks(subscription_id=subscription_id, limit=1000)
        gaps = [
            {
                "taskId": task["id"],
                "season": int(task.get("season") or 0),
                "episode": int(task.get("episode") or 0),
                "title": titles.get(
                    (int(task.get("season") or 0), int(task.get("episode") or 0))
                ),
            }
            for task in tasks
            if task["state"] == TaskState.WAITING_RESOURCE.value
            and task.get("season") is not None
            and task.get("episode") is not None
        ]
        gaps.sort(key=lambda item: (item["season"], item["episode"]))
        return gaps

    def commit_manual_pack(
        self, subscription_id: str, url: str, selections: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Queue the receive a person confirmed on the preview table.

        Nothing here talks to 115.  The transfer is written in ``pending`` and
        the episodes walk to 待转存, which is exactly the state the engine's own
        transfer step picks up -- so the receive keeps its baseline snapshot,
        its deadline and its failure handling instead of a second, thinner copy
        of them living behind a request handler.
        """

        subscription = self._subscription(subscription_id)
        wanted = {item["taskId"]: item for item in self.manual_pack_gaps(subscription_id)}
        chosen: List[Dict[str, Any]] = []
        for item in selections:
            task_id = str(item.get("taskId") or "")
            file_id = str(item.get("fileId") or "").strip()
            if task_id not in wanted:
                raise ValueError("这一集已经不在等待资源，请重新扫描分享链接")
            if not file_id:
                raise ValueError("选中的集没有对应文件")
            chosen.append({
                "taskId": task_id,
                "fileId": file_id,
                "fileName": str(item.get("fileName") or "").strip() or file_id,
            })
        if not chosen:
            raise ValueError("没有选择任何一集")

        drive, _ = self._default_drive()
        first = self.store.get_task(chosen[0]["taskId"])
        target_dir = self._transfer_target_dir(first)
        transfer = self.store.create_manual_transfer(
            url, drive["id"], target_dir,
            [item["taskId"] for item in chosen],
            [item["fileId"] for item in chosen],
        )
        for item in chosen:
            self.store.attach_manual_candidate(
                item["taskId"], url, item["fileName"],
                work_title=subscription.get("title"),
                # 人在预览表上挑中的那个文件名是外面给的，可以拿来实打实比一次。
                evidence_title=item["fileName"],
            )
        return {
            "transferId": transfer["id"],
            "targetDir": target_dir,
            "episodeCount": len(chosen),
            "fileCount": len(transfer.get("selected_file_ids") or []),
        }

    def manual_movie_gap(self, subscription_id: str) -> Optional[Dict[str, Any]]:
        """The one task a hand-pasted movie link is allowed to fill.

        ``manual_pack_gaps`` cannot answer this: it requires season and episode
        to be present, and a movie task carries neither.  That is why 手动补集
        has never worked for films -- the entry point checked a list that was
        empty by construction.  Kept as a sibling rather than folded in, so the
        per-episode checklist keeps its exact meaning.
        """

        subscription = self._subscription(subscription_id)
        if subscription.get("kind") != "movie":
            return None
        for task in self.store.list_tasks(subscription_id=subscription_id, limit=100):
            if task["state"] == TaskState.WAITING_RESOURCE.value:
                return {
                    "taskId": task["id"],
                    "season": 0,
                    "episode": 0,
                    "title": subscription.get("title"),
                }
        return None

    def _message_link_fills(
        self,
        subscription: Dict[str, Any],
        structure: Any,
        transfer_type: str,
    ) -> List[Dict[str, Any]]:
        """Which of this subscription's gaps one pasted link could fill.

        The two link families are answered with different confidence on
        purpose:

        A 115 share's real contents are only knowable by reading its directory,
        which is what 手动补集 already does.  So a share is judged on the season
        alone and the per-episode question is deferred to that scan -- guessing
        here would only produce a table the scan then contradicts.

        An offline link is the opposite: it delivers exactly the one file it
        names, ``parse_download_link_structure`` reads the episode off the
        link's own filename, and the commit submits it straight to 115.  A file
        whose name states no episode has nowhere to land, so it fills nothing
        rather than being guessed into the first gap.
        """

        target_season = int(subscription.get("season") or 0)
        if subscription.get("kind") == "movie":
            # 一个点名了季的链接不会是这部电影。
            if structure.kind == "tv":
                return []
            # 名字对不上就不补。剧集那条路上还有一次目录扫描兜底——文件名的
            # 集号对不上就自动落空；电影这条路一次外部核对都没有：确认之后直
            # 接转存，包里是什么文件就被改名成这部电影的正式名字。所以标题在
            # 这里不是提示，是闸门。读不出名字也算对不上：要补一部电影，消息
            # 里说出它叫什么不算苛求，而「不知道」正是最该停下的时候。
            if not self._title_agrees(structure, subscription):
                return []
            gap = self.manual_movie_gap(subscription["id"])
            return [gap] if gap else []

        gaps = self.manual_pack_gaps(subscription["id"])
        if not gaps:
            return []
        if transfer_type == "share":
            season = int(structure.season or 0)
            if season and target_season and season != target_season:
                return []
            return gaps
        wanted = {
            (int(group.season or 0) or target_season, int(episode))
            for group in structure.coverage_groups
            for episode in group.episodes
        }
        if not wanted:
            return []
        return [
            gap for gap in gaps
            if (int(gap["season"]), int(gap["episode"])) in wanted
        ]

    def preview_message_links(
        self, text: str, subscription_ids: Sequence[str],
    ) -> Dict[str, Any]:
        """Read a pasted message and say what it could fill. Reads only.

        Nothing here talks to 115 and nothing is written -- not a resource, not
        a candidate, not a transfer.  The scope is the subscriptions the person
        named: matching against the whole library would make「认错作品」a
        judgement the system makes silently, and that is the only way this
        feature can go badly wrong.
        """

        wanted_ids = list(dict.fromkeys(str(value) for value in subscription_ids if str(value or "").strip()))
        if not wanted_ids:
            raise ValueError("请先选择要比对的订阅")
        subscriptions = [self._subscription(value) for value in wanted_ids]
        references = extract_resource_references(text)
        known = self._known_resources(reference.url for reference in references)
        rows: List[Dict[str, Any]] = []
        for reference in references:
            structure = self._message_link_structure(text, reference, subscriptions)
            matches = []
            for subscription in subscriptions:
                fills = self._message_link_fills(
                    subscription, structure, reference.transfer_type,
                )
                if not fills:
                    continue
                matches.append({
                    "subscriptionId": subscription["id"],
                    "title": subscription["title"],
                    "kind": subscription.get("kind"),
                    "season": int(subscription.get("season") or 0),
                    # 每一部各自判断标题对不对得上。合成一个全局的布尔值会说
                    # 谎：一段消息同时命中两部时，另一部对得上并不能替这一部
                    # 作证——而「贴错了」恰恰是逐部发生的。
                    "titleAgrees": self._title_agrees(structure, subscription),
                    "fills": fills,
                })
            rows.append({
                # 回给界面的是分享的身份，不带访问码——normalize_share_url 摘掉
                # password 一类的参数，ed2k/magnet 原样透传。确认那一步会拿同
                # 一段原文重新提取，把码在服务端补回去，它一次都不用过网线。
                "url": normalize_share_url(reference.url),
                "transferType": reference.transfer_type,
                "transferLabel": transfer_label(reference.transfer_type),
                # 访问码只回一个「有没有」。它不回显，和资源库里那条早就移除的
                # reveal-access 接口是同一个决定。
                "hasAccessCode": bool(reference.access_code),
                "structuredTitle": structure.title,
                "season": structure.season,
                # 一条链接和你选的每一部都对不上名字：多半是这段消息里夹带的
                # 别的作品。仍然让勾——是你指名的作用域，不是系统的判断。
                "titleAgrees": any(match["titleAgrees"] for match in matches),
                "matches": matches,
                "state": "matched" if matches else "unmatched",
                # 这条链接资源库早就有了的话，说出来。分享的目录扫描每秒只发
                # 一个请求，一个深包要烧掉账号几分钟的限速预算——花在系统已经
                # 知道的东西上是纯粹的浪费。仍然让确认，是你指名的作用域。
                "knownResource": known.get(resource_share_hash(reference.url)),
            })
        return {
            "linkCount": len(rows),
            "subscriptionCount": len(subscriptions),
            "rows": rows,
        }

    def _known_resources(
        self, urls: Iterable[str],
    ) -> Dict[str, Dict[str, Any]]:
        """这些链接里，哪些资源库已经收录过了。

        认的是 ``resource_share_hash``：它先摘掉访问码，再把 115.com 和
        115cdn.com 这对别名归一。所以「同一个分享，这次带了码」不会被当成一条
        新链接——那正是转发补集最常见的形状。
        """

        hashes = list(dict.fromkeys(resource_share_hash(url) for url in urls))
        if not hashes:
            return {}
        slots = ", ".join("?" for _ in hashes)
        return {
            row["share_hash"]: {
                "resourceId": row["id"],
                "title": row["title"],
                "firstSeenAt": row["first_seen_at"],
                # 判过永久失效的也要说。资源库里有它，不等于它还能用。
                "permanentState": row["permanent_state"],
            }
            for row in self.conn.execute(
                f"""SELECT id, share_hash, title, first_seen_at, permanent_state
                      FROM resource_item WHERE share_hash IN ({slots})""",
                hashes,
            ).fetchall()
        }

    def _message_link_structure(
        self,
        text: str,
        reference: Any,
        subscriptions: Sequence[Dict[str, Any]],
    ) -> Any:
        """Read one link against the piece of the message that describes it.

        The channel indexer parses a link against the whole caption because a
        channel post is about one work.  A pasted message often is not, and a
        shared caption then makes every link claim the first work in the text.

        Which slice describes a given link cannot be decided by looking at the
        text alone -- 「第14集补链」 and 「另外 流浪地球2 2023」 are both the
        link's own line, and only one of them names a work.  The subscriptions
        settle it: they were named by a person, so the reading that agrees with
        one of them is the reading that was meant.  Nothing agrees -- a link
        for something not on the list -- and the most specific slice stands, so
        the row still says what it saw.
        """

        parse = (
            parse_resource_structure if reference.transfer_type == "share"
            else lambda caption: parse_download_link_structure(caption, reference.url)
        )
        # 整段消息只有链接时一条描述都挑不出来，那就照「什么都没说」解析：
        # 空标题在电影那条路上等于闸门关上，在剧集那条路上交给目录扫描。
        structures = [
            parse(caption) for caption in link_captions(text, reference.url)
        ] or [parse("")]
        return next(
            (
                structure for structure in structures
                if any(
                    self._title_agrees(structure, subscription)
                    for subscription in subscriptions
                )
            ),
            structures[0],
        )

    @staticmethod
    def _title_agrees(structure: Any, subscription: Dict[str, Any]) -> bool:
        """Whether the pasted text names the work the person picked.

        Only a hint.  They named the subscription explicitly, so a string
        comparison does not get to overrule them -- but a paste that landed on
        the wrong show is worth one line of warning before it is confirmed.
        """

        haystack = normalize_title(structure.title or "")
        if not haystack:
            return False
        return any(
            normalize_title(title) and normalize_title(title) in haystack
            for title in PipelineEngine._titles(subscription)
        )

    def commit_message_links(
        self, text: str, selections: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Act on the rows a person confirmed, through the paths that exist.

        Nothing new is invented here.  A 115 share bound for a series is handed
        to the same scan 手动补集 uses, because only that scan can say which
        file is which episode.  Everything else goes through
        ``attach_manual_candidate``: task-local, forced past candidate ranking,
        and deliberately not written to the catalog -- a link chosen for one
        episode must not be offered to episodes nobody chose it for.

        The original message comes back with the confirmation on purpose.  A
        115 share is useless without its access code, and the code was written
        beside the link in prose, not inside it -- re-reading the same text
        here recovers it without ever having sent it to a browser.
        """

        references = {
            normalize_share_url(item.url): item
            for item in extract_resource_references(text)
        }
        scan_jobs: List[Dict[str, Any]] = []
        attached: List[Dict[str, Any]] = []
        for selection in selections:
            url = str(selection.get("url") or "").strip()
            subscription_id = str(selection.get("subscriptionId") or "").strip()
            if not url or not subscription_id:
                raise ValueError("缺少链接或订阅")
            reference = references.get(normalize_share_url(url))
            if reference is None:
                raise ValueError("这条链接不在刚才那段消息里，请重新预览")
            subscription = self._subscription(subscription_id)
            transfer_type = reference.transfer_type
            url = (
                resource_url_with_access(reference.url, reference.access_code)
                if transfer_type == "share" else reference.url
            )
            if transfer_type == "share" and subscription.get("kind") != "movie":
                if not self.job_center:
                    raise ValueError("作业中心未就绪，无法扫描分享链接")
                job = self.job_center.enqueue_share_scan(subscription_id, url, "manual")
                scan_jobs.append({
                    "subscriptionId": subscription_id,
                    "title": subscription["title"],
                    "jobId": job["jobId"],
                })
                continue
            task_ids = [
                str(item) for item in (selection.get("taskIds") or [])
                if str(item or "").strip()
            ]
            if not task_ids:
                raise ValueError("这一条没有可以补的任务，请重新预览")
            open_gaps = {
                gap["taskId"] for gap in (
                    [self.manual_movie_gap(subscription_id)]
                    if subscription.get("kind") == "movie"
                    else self.manual_pack_gaps(subscription_id)
                ) if gap
            }
            for task_id in task_ids:
                if task_id not in open_gaps:
                    raise ValueError("这一集已经不在等待资源，请重新预览")
                self.store.attach_manual_candidate(
                    task_id, url, subscription["title"],
                    work_title=subscription.get("title"),
                )
                attached.append({"taskId": task_id, "subscriptionId": subscription_id})
        return {
            "scanJobs": scan_jobs,
            "attachedTaskCount": len(attached),
            "attachedTasks": attached,
        }

    def _default_drive(self) -> Tuple[Dict[str, Any], Pan115Client]:
        drives = [item for item in self.drive_repo.fetch_all() if item["kind"] == "pan115"]
        drive = next((item for item in drives if item.get("is_default")), None) or (drives[0] if drives else None)
        if not drive:
            raise RuntimeError("未配置 115 云盘")
        return drive, Pan115Client(drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy, self.conn)

    def _drive(self, drive_id: str) -> Tuple[Dict[str, Any], Pan115Client]:
        drive = next((item for item in self.drive_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive or drive["kind"] != "pan115":
            raise RuntimeError("任务绑定的 115 云盘不存在")
        return drive, Pan115Client(drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy, self.conn)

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
        return "emby"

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
            TaskState.PENDING_EMBY.value: TaskState.PENDING_EMBY,
            TaskState.AWAITING_EMBY.value: TaskState.PENDING_EMBY,
        }
        return mapping.get(state, TaskState.PENDING_SEARCH)

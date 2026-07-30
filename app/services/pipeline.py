import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote
from croniter import croniter

from app.domain import (
    CandidateMatcher,
    EpisodeFileMatcher,
    MissingEpisodeCalculator,
    TaskState,
    normalize_title,
    resource_share_hash,
    resource_url_with_access,
)
from app.config import CredentialStore
from app.pipeline_store import PipelineStore, SnapshotStore, iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.library_sync import EmbyLibrarySyncService
from app.services.organizer import AutoOrganizer, VIDEO_EXTENSIONS
from app.services.pan115 import (
    CloudFile, Pan115AccessCodeError, Pan115Client, Pan115ShareInvalidError,
    Pan115ShareUncertainError, Pan115DirectoryError,
)
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115CredentialError
from app.services.strm import atomic_write_text


logger = logging.getLogger("pipeline")


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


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
        self.library_sync = EmbyLibrarySyncService(media_repo, self.snapshots, config.httpProxy)
        self.organizer = AutoOrganizer()
        self.worker_task: Optional[asyncio.Task] = None
        self.scheduler_task: Optional[asyncio.Task] = None
        self.closed = False
        self._last_pansou_fetch_at: Optional[datetime] = None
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
        self.library_sync.proxy = config.httpProxy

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
                logger.exception("Pipeline task %s failed at state %s", task["id"], task["state"])
                try:
                    current = self.store.get_task(task["id"])
                    if isinstance(exc, (ValueError, FileExistsError, KeyError)):
                        self.store.fail(
                            task["id"], self._stage(current["state"]), "non_retryable_error",
                            str(exc), False, self._resume_state(current["state"]),
                        )
                    elif isinstance(exc, Pan115DirectoryError):
                        self._schedule_business_retry(current, str(exc), exc.code)
                    else:
                        self._schedule_business_retry(current, str(exc))
                except Exception:
                    logger.exception("Could not persist failure for task %s", task["id"])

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
                    following = croniter(row["cron"], now).get_next(datetime)
                    with self.conn:
                        self.conn.execute(
                            "UPDATE automation_schedule SET last_run_at = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
                            (iso(now), iso(following), iso(), row["id"]),
                        )
                except Exception:
                    logger.exception("Automation %s failed", row["id"])
            await self._refresh_pansou_health_if_due(now)
            self.store.prune_link_health()
            self.resources.prune()
            if self.telegram_source:
                try:
                    if self.job_center:
                        cutoff = iso(utcnow() - timedelta(minutes=10))
                        due_channels = self.conn.execute(
                            """SELECT id FROM telegram_channel
                               WHERE enabled = 1 AND access_state = 'available'
                                 AND (last_synced_at IS NULL OR last_synced_at <= ?)
                               ORDER BY COALESCE(last_synced_at, created_at)
                               LIMIT 10""",
                            (cutoff,),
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
                [item["url"] for item in ranked]
            )
            if any(item["share_hash"] not in invalid for item in ranked):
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
        """

        target = normalize_title(query or "")
        bound = woken = refreshed = checked = 0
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
            added = self.resources.classify_for_subscription(subscription)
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
        return {
            "subscriptions": checked,
            "bindings": bound,
            "woken": woken,
            "refreshed": refreshed,
        }

    async def reconcile_subscription(self, subscription: Dict[str, Any]) -> Dict[str, int]:
        tmdb_id = int(subscription["tmdb_id"])
        created = 0
        if subscription.get("kind") == "movie":
            if not self.snapshots.media_by_tmdb(tmdb_id, "movie"):
                _, was_created = self.store.create_task(subscription, 0, 0)
                created += int(was_created)
        else:
            if not self.tmdb:
                raise RuntimeError("TMDB API Key 未配置，无法计算已播出缺集")
            details = await self.tmdb.tv_show_details(tmdb_id)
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
            missing = MissingEpisodeCalculator.calculate(
                self.snapshots.aired_episodes(tmdb_id),
                self.snapshots.present_episodes(tmdb_id),
                seasons,
                int(subscription.get("start_episode") or 1),
            )
            for key in missing:
                _, was_created = self.store.create_task(subscription, key.season, key.episode)
                created += int(was_created)
        with self.conn:
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = ? WHERE id = ?",
                (iso(), subscription["id"]),
            )
        # Reconciliation only computes the local missing-media state.  Provider
        # retrieval is initiated explicitly by creation/recovery, new Emby
        # misses, a manual prewarm, or the conservative 12-hour refresh job.
        return {"created": created, "prewarmQueued": 0}

    async def _search(self, task: Dict[str, Any]) -> None:
        self.store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索本地统一资源库")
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
        ranked = self._local_catalog_candidates(task, subscription)
        candidates = self.store.replace_candidates(task["id"], ranked)
        if not candidates:
            self.store.transition(
                task["id"], TaskState.WAITING_RESOURCE, "search",
                "资源库暂无已结构化且覆盖目标季集的资源；可在订阅详情预热或在资源库完成分类",
            )
            return
        high = [item for item in candidates if item["high_confidence"]]
        if len(high) == 1:
            self.store.set_fields(task["id"], attempt_count=0)
            self.store.select_candidate(task["id"], high[0]["id"])
        else:
            self.store.transition(
                task["id"], TaskState.AWAITING_SELECTION, "search",
                "候选资源需要人工确认", {"attempt_count": 0},
            )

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

        if classify:
            self.resources.classify_for_subscription(subscription)
        ranked = self.resources.structured_search(
            int(task["tmdb_id"]), task["media_kind"],
            int(task.get("season") or 0), int(task.get("episode") or 0),
            subscription.get("resolution"), subscription.get("quality"), 100,
        )
        invalid_hashes = self.store.known_invalid_resources(
            [item["url"] for item in ranked]
        )
        return [item for item in ranked if item["share_hash"] not in invalid_hashes]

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
        if existing_keys == candidate_keys:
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

    async def _submit_transfer(self, task: Dict[str, Any]) -> None:
        candidate = self.store.selected_candidate(task["id"])
        if not candidate:
            self.store.fail(task["id"], "transfer", "candidate_missing", "未选择资源", True, TaskState.PENDING_SEARCH)
            return
        health = self.store.active_link_health(candidate["transfer_url"])
        forced = task.get("forced_candidate_id") == candidate["id"]
        if not forced:
            if health is None:
                try:
                    checks = await self._pansou_check([candidate])
                    health = checks.get(candidate["url_hash"])
                except PansouSearchError:
                    self._delay_link_recheck(task, "PanSou 链接检测暂时不可用", None)
                    return
            if health and health.get("state") == "bad":
                alternatives = [
                    item for item in self.store.candidates(task["id"], internal=True)
                    if item["id"] != candidate["id"]
                ]
                if alternatives:
                    self.store.transition(task["id"], TaskState.AWAITING_SELECTION, "link_check", "所选分享链接已失效，请选择其他候选", {"selected_candidate_id": None, "forced_candidate_id": None})
                else:
                    self._schedule_search_after_link_expiry(task, health)
                return
            if health and health.get("state") in {"locked", "uncertain", "unsupported"}:
                self._delay_link_recheck(task, health.get("summary") or "分享链接状态未确定", health.get("expires_at"))
                return
        drive, client = self._default_drive()
        transfer = self.store.find_or_create_transfer(
            task["id"], candidate["transfer_url"], drive["id"], self.config.tempDir
        )
        if transfer["state"] == "failed":
            self._schedule_invalid_share_retry(
                task, "该分享链接已由同批任务确认失效，未再次请求 115"
            )
            return
        if transfer["state"] == "pending":
            await client.ensure_dir_id(self.config.tempDir)
            baseline = await self._snapshot_temp(client)
            now = utcnow()
            transfer = self.store.update_transfer(
                transfer["id"], state="submitting", submit_result={"baselineIds": [item["id"] for item in baseline]},
                submitted_at=iso(now), deadline_at=iso(now + timedelta(minutes=90)), last_checked_at=iso(now),
            )
            try:
                result = await client.offload(candidate["transfer_url"], self.config.tempDir)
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
                self.resources.mark_share_invalid(
                    candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                    exc.code, str(exc),
                )
                self._schedule_invalid_share_retry(task, str(exc))
                return
            except Pan115ShareUncertainError as exc:
                self.store.update_transfer(
                    transfer["id"], state="failed",
                    failure_code="share_unavailable_uncertain",
                )
                self.resources.mark_share_suspected(
                    candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                    "share_unavailable_uncertain", str(exc),
                )
                self.store.fail(
                    task["id"], "transfer", "share_unavailable_uncertain",
                    "115 未明确确认分享失效，资源已标记为疑似失效，可重新检测或重试；"
                    f"{exc}",
                    True, TaskState.PENDING_SEARCH,
                )
                return
            transfer = self.store.update_transfer(
                transfer["id"], state="transferring",
                submit_result={"result": result, "baselineIds": [item["id"] for item in baseline]},
            )
        # A structured season pack is transferred only once.  Sibling episode
        # tasks covered by the same resource join the shared transfer after
        # 115 has accepted it; each still selects its own discovered video
        # file and completes the later organize/STRM/Emby stages independently.
        self.store.attach_transfer_for_covered_tasks(
            task["id"], candidate["id"], transfer["id"], drive["id"]
        )
        self.store.transition(
            task["id"], TaskState.TRANSFERRING, "transfer", "115 已接受转存，等待文件大小连续两次稳定",
            {"transfer_job_id": transfer["id"], "cloud_drive_id": drive["id"]},
            utcnow() + timedelta(seconds=120),
        )

    async def _pansou_check(self, candidates: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Check uncached links once and persist only compact per-link state."""
        now = utcnow()
        check_urls = [
            resource_url_with_access(item["url"], item.get("_access_code"))
            for item in candidates
        ]
        cached = self.store.link_health_for(check_urls)
        due = []
        for item in candidates:
            current = cached.get(item["url_hash"])
            expires = parse_iso(current.get("expires_at")) if current else None
            if current and (expires is None or expires > now):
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

    def _schedule_invalid_share_retry(self, task: Dict[str, Any], detail: str) -> None:
        delay = timedelta(minutes=30)
        self.store.transition(
            task["id"], TaskState.PENDING_SEARCH, "transfer",
            f"分享资源不可用，已排除该链接；30 分钟后重新搜索：{detail}",
            {"selected_candidate_id": None}, utcnow() + delay,
        )

    async def _confirm_transfer(self, task: Dict[str, Any]) -> None:
        transfer = self.store.get_transfer(task["transfer_job_id"])
        drive, client = self._drive(transfer["drive_id"])
        if transfer["state"] == "failed":
            self.store.fail(task["id"], "transfer", "transfer_failed", "共享转存任务失败", True, TaskState.PENDING_TRANSFER)
            return
        if transfer["state"] != "completed":
            last_checked = parse_iso(transfer.get("last_checked_at"))
            if last_checked and utcnow() - last_checked < timedelta(seconds=120):
                self.store.release(task["id"], last_checked + timedelta(seconds=120))
                return
            deadline = parse_iso(transfer.get("deadline_at"))
            if deadline and utcnow() >= deadline:
                self.store.update_transfer(transfer["id"], state="failed")
                self.store.fail(task["id"], "transfer", "transfer_timeout", "115 转存 90 分钟内未完成", True, TaskState.PENDING_TRANSFER)
                return
            snapshot = await self._snapshot_temp(client)
            baseline_ids = set((transfer.get("submit_result") or {}).get("baselineIds") or [])
            discovered = [item for item in snapshot if item["id"] not in baseline_ids]
            previous = transfer.get("discovered_files") or []
            same_sizes = bool(discovered) and self._file_sizes(discovered) == self._file_sizes(previous)
            stable = int(transfer.get("stable_observations") or 0) + 1 if same_sizes else 0
            transfer = self.store.update_transfer(
                transfer["id"], discovered_files=discovered, stable_observations=stable,
                last_checked_at=iso(), state="completed" if stable >= 2 else "transferring",
            )
            if transfer["state"] != "completed":
                self.store.release(task["id"], utcnow() + timedelta(seconds=120))
                return

        selected = self._select_discovered_file(task, transfer.get("discovered_files") or [])
        if not selected:
            self.store.fail(
                task["id"], "transfer", "file_not_matched",
                "转存已稳定，但未找到与本任务季集明确匹配的视频文件", True, TaskState.PENDING_TRANSFER,
            )
            return
        self.store.transition(
            task["id"], TaskState.PENDING_ORGANIZE, "transfer", "转存文件已确认稳定",
            {"cloud_file_id": selected["id"], "pickcode": selected.get("pickcode"),
             "cloud_path": selected["path"], "attempt_count": 0},
            utcnow(),
        )

    async def _organize(self, task: Dict[str, Any]) -> None:
        self.store.transition(task["id"], TaskState.ORGANIZING, "organize", "开始整理本任务文件")
        subscription = self._subscription(task["subscription_id"])
        _, client = self._drive(task["cloud_drive_id"])
        source = CloudFile(
            task["cloud_file_id"], Path(task["cloud_path"]).name, task["cloud_path"], 0, False,
            pickcode=task.get("pickcode"),
        )
        category = self._category(subscription)
        result = await self.organizer.organize_task_file(client, source, task, category, self.config.targetDir)
        self.store.transition(
            task["id"], TaskState.PENDING_STRM, "organize", "115 文件已按标准目录整理",
            {"cloud_path": result["cloudPath"], "attempt_count": 0}, utcnow(),
        )

    async def _generate_strm(self, task: Dict[str, Any]) -> None:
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
        content = (
            f"{self.config.redirectBaseURL.rstrip('/')}/redirect?path={quote(cloud_path)}"
            f"&pickcode={quote(task.get('pickcode') or '')}&driveId={quote(task['cloud_drive_id'])}"
        )
        atomic_write_text(local_path, content)
        self.store.transition(
            task["id"], TaskState.PENDING_EMBY, "strm", "STRM 已安全写入 NAS",
            {"local_strm_path": str(local_path), "attempt_count": 0}, utcnow(),
        )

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
            utcnow() + timedelta(seconds=60),
        )

    async def _confirm_emby(self, task: Dict[str, Any]) -> None:
        await self.sync_library_and_prewarm()
        found = None
        if task["media_kind"] == "movie":
            found = self.snapshots.media_by_tmdb(int(task["tmdb_id"]), "movie")
        elif (int(task["season"]), int(task["episode"])) in self.snapshots.present_episodes(int(task["tmdb_id"])):
            row = self.conn.execute(
                """SELECT emby_item_id FROM emby_episode_snapshot
                   WHERE tmdb_id = ? AND season = ? AND episode = ? LIMIT 1""",
                (int(task["tmdb_id"]), int(task["season"]), int(task["episode"])),
            ).fetchone()
            found = dict(row) if row else None
        if found:
            item_id = found.get("emby_item_id")
            self.store.transition(
                task["id"], TaskState.COMPLETED, "emby", "Emby 已确认入库",
                {"emby_item_id": item_id},
            )
            if self.config.enableTgNotify:
                label = task["title"] if task["media_kind"] == "movie" else f"{task['title']} S{int(task['season']):02d}E{int(task['episode']):02d}"
                await self.notify.send("MediaVault 入库完成", f"{label} 已被 Emby 识别。")
            return
        attempts = int(task.get("attempt_count") or 0) + 1
        if attempts >= 20:
            self.store.fail(task["id"], "emby", "emby_timeout", "Emby 20 分钟内未识别新 STRM", True, TaskState.PENDING_EMBY)
        else:
            self.store.set_fields(task["id"], attempt_count=attempts, lease_until=None, next_run_at=iso(utcnow() + timedelta(seconds=60)))

    async def _snapshot_temp(self, client: Pan115Client) -> List[Dict[str, Any]]:
        queue = [self.config.tempDir]
        files: List[Dict[str, Any]] = []
        expanded = 0
        while queue and expanded < 20:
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
        return files

    def _select_discovered_file(self, task: Dict[str, Any], files: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        videos = [item for item in files if Path(item["name"]).suffix.lower() in VIDEO_EXTENSIONS]
        if task["media_kind"] == "movie":
            subscription = self._subscription(task["subscription_id"])
            titles = self._titles(subscription)
            matched = [item for item in videos if CandidateMatcher.evaluate(
                item.get("path") or item["name"], titles, 0, 0, "movie"
            )["high_confidence"]]
            if matched:
                return max(matched, key=lambda item: int(item.get("size") or 0))
            return max(videos, key=lambda item: int(item.get("size") or 0)) if len(videos) == 1 else None

        ranked = []
        for item in videos:
            value = item.get("path") or item["name"]
            score = EpisodeFileMatcher.score(value, int(task["season"]), int(task["episode"]))
            if score:
                ranked.append((score, item))
        if ranked:
            best = max(score for score, _ in ranked)
            winners = [item for score, item in ranked if score == best]
            if len(winners) == 1:
                return winners[0]
        return None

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

    def _default_drive(self) -> Tuple[Dict[str, Any], Pan115Client]:
        drives = [item for item in self.drive_repo.fetch_all() if item["kind"] == "pan115"]
        drive = next((item for item in drives if item.get("is_default")), None) or (drives[0] if drives else None)
        if not drive:
            raise RuntimeError("未配置 115 云盘")
        return drive, Pan115Client(drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy)

    def _drive(self, drive_id: str) -> Tuple[Dict[str, Any], Pan115Client]:
        drive = next((item for item in self.drive_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive or drive["kind"] != "pan115":
            raise RuntimeError("任务绑定的 115 云盘不存在")
        return drive, Pan115Client(drive["id"], drive["name"], drive.get("configs", {}), self.config.httpProxy)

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

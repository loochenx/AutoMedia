from __future__ import annotations
from typing import Callable
import sqlite3
from app.config import AppConfig
from app.db import SubscriptionRepo
from app.services.pipeline_capabilities import PipelineJobs
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.domain import (
    TaskState,
    normalize_title,
)
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.profiling import span
from app.resource_catalog import ResourceCatalog
from app.repositories import write_transaction
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.services.pipeline_matching import (
    subscription_titles,
)
from app.services.pipeline_search import SearchStage
from app.services.episode_identity.source_projection import project_waiting_series
from app.services.episode_identity.source_wakeup import wake_source_targets


logger = logging.getLogger("pipeline.resources")

AUTOMATIC_PREWARM_REASONS = {"inventory_new_missing", "subscription_initial"}


class ResourceSupply:
    _RESOURCE_SEARCH_STATES = {
        TaskState.PENDING_SEARCH.value,
        TaskState.SEARCHING.value,
        TaskState.WAITING_RESOURCE.value,
        TaskState.AWAITING_SELECTION.value,
    }
    _titles = staticmethod(subscription_titles)

    def __init__(
        self,
        conn: sqlite3.Connection,
        store: PipelineStore,
        resources: ResourceCatalog,
        subscriptions: SubscriptionRepo,
        config: Callable[[], AppConfig],
        pansou: Callable[[], PansouSearchEngine | None],
        jobs: Callable[[], PipelineJobs | None],
        refresh_candidates: Callable[..., int],
        search: Callable[[], SearchStage],
    ):
        self.conn, self.store, self.resources = conn, store, resources
        self.subscription_repo, self._config, self._pansou = subscriptions, config, pansou
        self._jobs = jobs
        self._search = search
        self.refresh_awaiting_selection_candidates = refresh_candidates
        self._last_pansou_fetch_at: datetime | None = None

    @property
    def config(self) -> AppConfig:
        return self._config()

    @property
    def job_center(self) -> PipelineJobs | None:
        return self._jobs()

    def prewarm_allowed(self, reason: str) -> bool:
        """Whether ``resourcePrewarmScope`` lets an automatic prewarm through.

        A manual prewarm is never gated.  The setting describes what AutoMedia
        does on its own, not what an administrator is allowed to ask for.
        """
        if reason not in AUTOMATIC_PREWARM_REASONS:
            return True
        scope = getattr(self.config, "resourcePrewarmScope", "") or "subscriptions"
        if scope == "disabled":
            return False
        if scope == "missing":
            return reason == "inventory_new_missing"
        return True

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
        """Schedule conservative local-catalog misses for one subscription.

        Automatic callers use ``force=False``.  They must have a current
        missing pipeline task with no structured local candidate.  Manual
        prewarm remains intentionally forceful so an administrator can refresh
        a stale result on demand.
        """

        if not self.prewarm_allowed(reason):
            return 0
        queries = self.resource_prewarm_queries(
            subscription,
            season=season,
            force=force,
        )
        queued = 0
        for query in queries:
            if queued >= max(1, max_jobs):
                break
            result = self.resources.schedule_fetch(
                "pansou",
                query["title"],
                subscription.get("kind") or "tv",
                query["season"],
                priority=priority,
                reason=reason,
                force=force,
            )
            if fetch_ids is not None and result["jobId"] and result["jobId"] not in fetch_ids:
                fetch_ids.append(result["jobId"])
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

        if not force and not self.resource_refresh_eligibility(subscription, season=season)["eligible"]:
            return []
        # PanSou sends only the keyword. One query covers every season.
        target_season = int(season if season is not None else subscription.get("season") or 0)
        titles = subscription_titles(subscription, include_tmdb=False)[:3]
        english_title = subscription.get("tmdb_english_title")
        if english_title and english_title not in titles:
            titles.append(english_title)
        return [
            {"title": title, "season": target_season}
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
        Telegram, TMDB, or 115 so it is safe for frequent reconciliation
        and for the periodic scheduler's candidate scan.
        """

        if not subscription.get("enabled") or subscription.get("archived_at") or subscription.get("reconcile_token"):
            return {
                "eligible": False,
                "reason": "inactive",
                "seasons": [],
                "missingCount": 0,
                "waitingCount": 0,
            }
        states = sorted(self._RESOURCE_SEARCH_STATES)
        tasks = self.conn.execute(
            f"""SELECT pipeline_task.*, b.episode_id, e.series_id FROM pipeline_task
                LEFT JOIN episode_task_binding b ON b.task_id=pipeline_task.id
                LEFT JOIN episode_identity e ON e.id=b.episode_id
                WHERE subscription_id=? AND history_hidden_at IS NULL
                  AND state IN ({','.join('?' for _ in states)})
                  AND episode_hold_reason IS NULL AND delivery_hold_reason IS NULL
                  AND completion_policy='asset_delivery_v1'
                  AND (? IS NULL OR season=?) AND {ACTIVE_SUBSCRIPTION_SQL}""",
            (subscription["id"], *states, season, season),
        ).fetchall()
        if tasks:
            self.resources.classify_subscription_work(subscription)
        missing = 0
        seasons: set[int] = set()
        waiting = 0
        search = self._search()
        ready: dict[str, set[str]] = {}
        for task in tasks:
            ranked, _ = search.eligible_candidates(dict(task), subscription)
            if any(not item.get("auto_excluded") for item in ranked):
                if task["series_id"] and (
                    task["state"] == "waiting_resource"
                    or (task["state"] == "pending_search" and (task["next_run_at"] or "") > iso())
                ):
                    ready.setdefault(task["series_id"], set()).add(task["episode_id"])
                continue
            missing += 1
            seasons.add(task["season"])
            waiting += int(task["state"] == TaskState.WAITING_RESOURCE.value)
        # Older releases could finish projection without waking a task. Recheck
        # eligible candidates under the write lock even if no new source arrives.
        for series_id, targets in ready.items():
            with write_transaction(self.conn):
                wake_source_targets(self.conn, series_id, targets, checkpoint=lambda: None)
        if not missing:
            return {
                "eligible": False,
                "reason": "local_candidate_available",
                "seasons": [],
                "missingCount": 0,
                "waitingCount": 0,
            }
        return {
            "eligible": True,
            "reason": None,
            "seasons": sorted(seasons),
            "missingCount": missing,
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
                    subscription["id"],
                    result="skipped",
                    skip_reason="inactive",
                    evaluated=True,
                )
                continue
            if not ignore_timing and next_eligible and next_eligible > now:
                self.record_resource_refresh(
                    subscription["id"],
                    result="skipped",
                    skip_reason="cooldown",
                    evaluated=True,
                )
                continue
            eligibility = self.resource_refresh_eligibility(subscription)
            if not eligibility["eligible"]:
                self.record_resource_refresh(
                    subscription["id"],
                    result="skipped",
                    skip_reason=eligibility["reason"],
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
            "next_eligible_at": iso(next_eligible_at)
            if next_eligible_at
            else current.get("next_eligible_at"),
            "last_job_id": job_id if job_id is not None else current.get("last_job_id"),
            "last_error_code": (
                None
                if clear_error
                else (error_code if error_code is not None else current.get("last_error_code"))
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
        from app.application.upgrade_catalog_search import FETCH_PREFIX, authorize_fetch
        try:
            authorize_fetch(self.conn, self.config, job)
        except (ValueError, KeyError):
            with write_transaction(self.conn):
                self.conn.execute(
                    """UPDATE resource_fetch_job SET state='completed',error_code='upgrade_scope_changed',
                       lease_until=NULL,updated_at=?,completed_at=?
                       WHERE id=? AND state='running' AND attempt_count=?""",
                    (iso(),iso(),job["id"],job["attempt_count"]),
                )
            return
        engine = self._pansou()
        if not engine:
            self.resources.finish_fetch(job, "failed", error_code="not_configured")
            return
        try:
            self._last_pansou_fetch_at = utcnow()
            hits = await engine.search(job["query_text"], int(job.get("season") or 0) or None,
                                       **({"refresh": True} if job.get("reason") == "gap_deep" else {}))
        except PansouSearchError as exc:
            self.resources.finish_fetch(
                job,
                "failed",
                error_code="rate_limited" if exc.status_code == 429 else "unavailable",
                retry_after=exc.retry_after,
            )
            return
        # A restart must expose either the full catalog result or a reclaimable fetch.
        with write_transaction(self.conn):
            query_id = self.resources.finish_fetch(job, "success", len(hits))
            self.resources.ingest_pansou(query_id, hits)
        # Rule discovery only publishes catalog rows. Ordinary subscription
        # classification/notification runs on its established independent paths.
        if not (job.get("reason") or "").startswith(FETCH_PREFIX):
            self.classify_collected_resources(query=str(job.get("query_text") or ""))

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

    def _classify_collected_resources(self, query: Optional[str] = None) -> Dict[str, int]:
        target = normalize_title(query or "")
        bound = woken = refreshed = checked = 0
        metadata_targets: list[int] = []
        for subscription in self.subscription_repo.fetch_all():
            if not subscription.get("enabled"):
                continue
            titles = self._titles(subscription)
            if target and not any(
                target in normalize_title(title) or normalize_title(title) in target
                for title in titles
                if normalize_title(title)
            ):
                continue
            checked += 1
            with span("classify.match"):
                added = self.resources.classify_subscription_work(subscription)
            if added and subscription.get("kind") == "tv":
                metadata_targets.append(subscription["tmdb_id"])
            if not added:
                continue
            bound += added
            if subscription["kind"] == "tv":
                woken += project_waiting_series(self.conn, int(subscription["tmdb_id"]))
            else:
                woken += self.store.wake_waiting_resources(int(subscription["tmdb_id"]), "movie")
            refreshed += self.refresh_awaiting_selection_candidates(
                subscription,
                season=int(subscription.get("season") or 0) or None,
            )
        self._enqueue_identity_metadata(metadata_targets)
        return {
            "subscriptions": checked,
            "bindings": bound,
            "woken": woken,
            "refreshed": refreshed,
        }

    def _enqueue_identity_metadata(self, tmdb_ids: list[int]) -> None:
        if self.job_center is None:
            return
        cutoff = (utcnow() - timedelta(days=1)).isoformat()
        for tmdb_id in dict.fromkeys(tmdb_ids):
            recent = self.conn.execute("""SELECT 1 FROM job_run WHERE kind='episode_metadata_sync'
                AND target_id=? AND COALESCE(completed_at,created_at)>? LIMIT 1""", (str(tmdb_id),cutoff)).fetchone()
            if not recent:
                self.job_center.enqueue_episode_metadata(tmdb_id, "auto")

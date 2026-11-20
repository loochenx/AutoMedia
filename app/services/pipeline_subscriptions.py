from __future__ import annotations
from typing import Callable
import sqlite3
from app.db import SubscriptionRepo
from app.services.tmdb import TMDBClient
import logging
from datetime import timedelta
from typing import Any, Dict, Optional
from app.services.runtime_scheduler import next_local_cron as next_local_cron

from app.application.subscription_progress import schedule_seasons, subscription_progress
from app.episode_store import EpisodeCache
from app.api_utils import tmdb_poster_path
from app.pipeline_store import PipelineStore, iso, utcnow
from app.services.library_inventory import LibraryInventory
from app.services.pipeline_transfer import (
    TRANSFER_RECEIVE_MAX_CHECKS as TRANSFER_RECEIVE_MAX_CHECKS,
)
from app.services.pipeline_search import SearchStage
from app.services.episode_eligibility import EpisodeEligibility


logger = logging.getLogger("pipeline.subscriptions")


class SubscriptionReconciliation:
    def __init__(
        self,
        conn: sqlite3.Connection,
        store: PipelineStore,
        snapshots: LibraryInventory,
        subscriptions: SubscriptionRepo,
        tmdb: Callable[[], TMDBClient | None],
        search: Callable[[], SearchStage],
    ):
        self.conn, self.store, self.snapshots = conn, store, snapshots
        self.subscription_repo, self._tmdb, self._search = subscriptions, tmdb, search

    @property
    def tmdb(self) -> TMDBClient | None:
        return self._tmdb()

    @property
    def search(self) -> SearchStage:
        return self._search()

    async def reconcile_all(self) -> Dict[str, int]:
        created = 0
        checked = 0
        for subscription in self.subscription_repo.fetch_all():
            if not subscription.get("enabled"):
                continue
            result = await self.reconcile_subscription(subscription)
            checked += 1
            created += result["created"]
        return {"subscriptions": checked, "created": created}

    def subscription_settled(self, subscription: Dict[str, Any]) -> bool:
        if not subscription.get("enabled") or subscription.get("archived_at") or subscription.get("reconcile_token"):
            return False
        library = self.snapshots.local_reader()
        tmdb_id = int(subscription["tmdb_id"])
        if subscription["kind"] == "movie":
            return bool(library.media_by_tmdb(tmdb_id, "movie"))
        return subscription_progress(
            subscription, library.cached_episodes(tmdb_id), library.present_episodes(tmdb_id),
            library.subscription_schedule(tmdb_id), library.series_status(tmdb_id),
        ).complete

    async def reconcile_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        library = self.snapshots.local_reader()
        library.require_current()
        if not force and self.subscription_settled(subscription):
            return {"created": 0, "createdTasks": [], "adopted": 0, "prewarmQueued": 0, "settled": True}
        tmdb_id = int(subscription["tmdb_id"])
        first_air_date: Optional[str] = None
        poster_path: Optional[str] = None
        manifest = library.subscription_schedule(tmdb_id) if subscription["kind"] == "tv" else None
        if subscription["kind"] == "tv":
            tmdb = self.tmdb
            if tmdb is None:
                raise RuntimeError("TMDB API Key 未配置，无法计算已播出缺集")
            details = await tmdb.tv_show_details(tmdb_id, force=True) if force else await tmdb.tv_show_details(tmdb_id)
            if (error := getattr(details, "fetch_error", None)) is not None:
                raise error
            first_air_date = details.first_air_date
            poster_path = tmdb_poster_path(details.poster_path)
            counts = details.expected_episodes
            previous_counts = schedule_seasons(manifest)
            seasons = (
                [int(subscription["season"])] if subscription.get("season") is not None
                else sorted(season for season in counts if season > 0)
            )
            cache = EpisodeCache(self.conn)
            for season in seasons:
                cached = cache.tmdb_season_fetched_at(tmdb_id, season)
                if force or not cached or utcnow() - cached > timedelta(hours=6) or counts.get(season) != previous_counts.get(season):
                    episodes = await tmdb.season_episodes(tmdb_id, season)
                    cache.replace_tmdb_episodes(tmdb_id, episodes, season=season)
            cache.record_subscription_schedule(
                tmdb_id, counts, getattr(details, "last_aired_season", None), getattr(details, "status", None),
            )
        # Scope may have changed while fetching TMDB. The new scope has its own queued reconciliation.
        current = self.conn.execute("SELECT * FROM subscription WHERE id=?", (subscription["id"],)).fetchone()
        if (not current or not current["enabled"] or current["archived_at"]
                or any(current[key] != subscription.get(key) for key in ("season", "start_episode", "reconcile_token"))):
            return {"created": 0, "createdTasks": [], "adopted": 0, "prewarmQueued": 0, "scopeChanged": True}
        subscription = dict(current)
        with library.catalog.snapshot():
            library.require_current()
            if subscription["kind"] == "movie":
                present = {(0, 0)} if library.media_by_tmdb(tmdb_id, "movie") else set()
                progress = subscription_progress(subscription, [], present)
            else:
                progress = subscription_progress(
                    subscription, library.cached_episodes(tmdb_id), library.present_episodes(tmdb_id),
                    library.subscription_schedule(tmdb_id), library.series_status(tmdb_id),
                )
        EpisodeEligibility(self.conn).reconcile(subscription["id"])
        naming = {**subscription, "first_air_date": subscription.get("first_air_date") or first_air_date}
        created_tasks = []
        for season, episode in sorted(progress.missing):
            task, created = self.store.create_task(naming, season, episode)
            if created:
                created_tasks.append(task)
        from app.application.inventory_reconciliation import adopt_local_assets

        adopted = adopt_local_assets(self.conn, self.store, library, subscription)
        if subscription.get("reconcile_token"):
            for row in self.conn.execute(
                """SELECT id,season,episode FROM pipeline_task WHERE subscription_id=?
                   AND state='pending_transfer' AND delivery_reservation_id IS NOT NULL""", (subscription["id"],),
            ).fetchall():
                if (row["season"], row["episode"]) in progress.present:
                    from app.application.delivery_reservation import DeliveryReservationService

                    if DeliveryReservationService(self.conn).can_cancel_task_claim(row["id"]):
                        self.store.cancel(row["id"])
        with self.conn:
            # 整理 names the library folder from this date and looks nothing up
            # itself, so a subscription that arrived without one -- everything
            # created by 追更订阅, and everything predating the column -- would
            # file the show with no year at all, which the player then fails to match.
            # COALESCE keeps whatever the subscriber already supplied.
            # poster_path comes along for the ride: 入库通知 puts the poster on
            # the card, and the details call above already carries one.  Only
            # TV reaches this branch, which is exactly where the gap was --
            # a movie subscription stores its poster when it is created.
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = ?, "
                "first_air_date = COALESCE(first_air_date, ?), "
                "poster_path = COALESCE(poster_path, ?), reconcile_token=NULL WHERE id = ? AND reconcile_token IS ?",
                (iso(), first_air_date, poster_path, subscription["id"], subscription.get("reconcile_token")),
            )
        # Reconciliation only computes the local missing-media state.  Provider
        # retrieval is initiated explicitly by creation/recovery, new local inventory
        # misses, a manual prewarm, or the conservative 12-hour refresh job.
        return {"created": len(created_tasks), "createdTasks": created_tasks, "adopted": adopted,
                "prewarmQueued": 0, "settled": False}

    def _waiting_resource_detail(self, subscription: Dict[str, Any]) -> str:
        return self.search.waiting_detail(subscription)

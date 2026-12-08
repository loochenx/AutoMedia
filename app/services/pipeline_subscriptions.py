from __future__ import annotations
from typing import Callable
import sqlite3
from app.db import SubscriptionRepo
from app.services.tmdb import TMDBClient
import logging
from datetime import timedelta
from typing import Any, Dict, Optional

import httpx

from app.application.inventory_reconciliation import adopt_local_assets
from app.application.subscription_progress import SCHEDULE_MAX_AGE, schedule_seasons, subscription_progress
from app.domain import series_ended
from app.episode_store import EpisodeCache
from app.api_utils import tmdb_poster_path
from app.application.pipeline_delivery_context import DeliveryContextError
from app.pipeline_store import PipelineStore, iso, utcnow
from app.services.library_inventory import FilesystemLibrary, InventoryUnavailable, LibraryInventory
from app.services.episode_identity.inventory_projection import projection_enabled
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
        _, files = library.verified_media_snapshot(subscription["kind"], tmdb_id)
        present = {(row["season"] or 0, row["episode"] or 0) for row in files}
        if subscription["kind"] == "movie":
            return bool(present)
        progress = subscription_progress(
            subscription, library.cached_episodes(tmdb_id), present,
            library.subscription_schedule(tmdb_id), library.series_status(tmdb_id),
        )
        return progress.complete and progress.schedule_current

    async def _refresh_schedule(
        self, subscription: dict, cache: EpisodeCache, manifest: dict | None,
        retries: dict[int, sqlite3.Row], *, force: bool,
    ) -> tuple[str | None, str | None, str | None]:
        tmdb = self.tmdb
        if tmdb is None:
            raise RuntimeError("TMDB API Key 未配置，无法计算已播出缺集")
        tmdb_id = int(subscription["tmdb_id"])
        details = await tmdb.tv_show_details(tmdb_id, force=True) if force else await tmdb.tv_show_details(tmdb_id)
        if (error := getattr(details, "fetch_error", None)) is not None:
            raise error

        if (english_title := getattr(details, "english_title", None)) and english_title != subscription.get("tmdb_english_title"):
            with self.conn:
                self.conn.execute(
                    "UPDATE subscription SET tmdb_english_title=? WHERE id=? AND tmdb_id=? AND kind='tv'",
                    (english_title, subscription["id"], tmdb_id),
                )
            subscription["tmdb_english_title"] = english_title

        counts = details.expected_episodes
        previous_counts = schedule_seasons(manifest)
        last_aired = getattr(details, "last_aired_season", None)
        status = getattr(details, "status", None)
        reporting_status = status or cache.series_status(tmdb_id)
        selected = subscription.get("season")
        seasons = [int(selected)] if selected is not None else sorted(season for season in counts if season > 0)
        retry_times: list[str] = []
        now = utcnow()
        for season in seasons:
            retry = retries.get(season)
            if retry is not None and not force and retry["next_retry_at"] > iso(now):
                retry_times.append(retry["next_retry_at"])
                continue
            cached = cache.tmdb_season_fetched_at(tmdb_id, season)
            interval = SCHEDULE_MAX_AGE if series_ended(reporting_status) or (
                last_aired is not None and last_aired > season
            ) else timedelta(hours=6)
            if not (force or retry is not None or not cached or now - cached > interval
                    or counts.get(season) != previous_counts.get(season)):
                continue
            try:
                episodes = await tmdb.season_episodes(tmdb_id, season)
                numbers = {row["episode"] for row in episodes}
                expected_count = counts.get(season, previous_counts.get(season))
                if (len(numbers) != len(episodes)
                        or (expected_count is not None and len(numbers) != expected_count)
                        or any(type(number) is not int or number < 1 for number in numbers)
                        or any(row["season"] != season for row in episodes)):
                    raise ValueError("TMDB 返回的季度排期不完整")
            except (httpx.HTTPError, ValueError, TypeError, KeyError, TimeoutError) as exc:
                retry_times.append(cache.defer_season(tmdb_id, season, retry["attempts"] if retry is not None else 0))
                logger.warning("TMDB season refresh deferred for %s S%s (%s)", tmdb_id, season, type(exc).__name__)
                continue
            cache.replace_tmdb_episodes(tmdb_id, episodes, season=season)
        cache.record_subscription_schedule(tmdb_id, counts, last_aired, status)
        return details.first_air_date, tmdb_poster_path(details.poster_path), min(retry_times, default=None)

    async def _adopt(self, library, subscription, snapshot):
        if subscription["kind"] != "tv" or not projection_enabled(self.conn, int(subscription["tmdb_id"])):
            return adopt_local_assets(self.conn, self.store, library, subscription, snapshot=snapshot)

        from app.file_work import filesystem_work

        def adopt(own, stop):
            def checkpoint():
                if stop.is_set():
                    raise InterruptedError("identity_inventory_reuse_cancelled")
            reader = FilesystemLibrary(own, library.root_id, library.binding_version, library.configured_path)
            return adopt_local_assets(own, PipelineStore(own), reader, subscription, snapshot=snapshot, checkpoint=checkpoint)

        return await filesystem_work(self.conn, lambda: None, adopt)

    def _current_scope(self, previous: dict) -> dict | None:
        current = self.subscription_repo.get(previous["id"])
        if (not current or not current["enabled"] or current["archived_at"]
                or any(current[key] != previous.get(key) for key in ("season", "start_episode", "reconcile_token"))):
            return None
        return current

    def _require_current_inventory_selection(self, library: FilesystemLibrary) -> None:
        configured = self.snapshots.local_reader()
        if (configured.root_id, configured.binding_version, configured.configured_path) != (
            library.root_id, library.binding_version, library.configured_path
        ):
            raise InventoryUnavailable("inventory_not_current", root_id=configured.root_id)

    async def reconcile_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        outcome: Dict[str, Any] = {"created": 0, "createdTasks": [], "adopted": 0, "prewarmQueued": 0}
        if not subscription.get("enabled") or subscription.get("archived_at"):
            return {**outcome, "scopeChanged": True}
        library = self.snapshots.local_reader()
        tmdb_id = int(subscription["tmdb_id"])
        is_series = subscription["kind"] == "tv"
        snapshot = library.verified_media_snapshot(subscription["kind"], tmdb_id)
        state, files = snapshot
        present = {(row["season"] or 0, row["episode"] or 0) for row in files}
        adopted = await self._adopt(library, subscription, snapshot)

        cache = EpisodeCache(self.conn)
        manifest = cache.subscription_schedule(tmdb_id) if is_series else None
        cached_episodes = cache.cached_episodes(tmdb_id) if is_series else []
        status = cache.series_status(tmdb_id) if is_series else None
        progress = subscription_progress(subscription, cached_episodes, present, manifest, status)
        first_air_date: Optional[str] = None
        poster_path: Optional[str] = None
        season_retry_at: Optional[str] = None
        refreshed = False
        if is_series:
            season = subscription.get("season")
            known_seasons = schedule_seasons(manifest)
            retries = {
                key: retry for key, retry in cache.season_retries(tmdb_id).items()
                if key == season or (season is None and key > 0 and key in known_seasons)
            }
            if force or not progress.schedule_current or retries:
                first_air_date, poster_path, season_retry_at = await self._refresh_schedule(
                    subscription, cache, manifest, retries, force=force,
                )
                refreshed = True

        # A command may have changed scope while TMDB was being fetched.
        current = self._current_scope(subscription)
        if current is None:
            return {**outcome, "adopted": adopted, "scopeChanged": True}
        subscription = current
        self._require_current_inventory_selection(library)
        if refreshed:
            # Reuse the inventory snapshot unless a scan or binding change
            # invalidated it while a provider request was in progress.
            try:
                library.require_snapshot(state)
            except InventoryUnavailable:
                snapshot = library.verified_media_snapshot(subscription["kind"], tmdb_id)
                state, files = snapshot
                present = {(row["season"] or 0, row["episode"] or 0) for row in files}
                adopted += await self._adopt(library, subscription, snapshot)
                current = self._current_scope(subscription)
                if current is None:
                    return {**outcome, "adopted": adopted, "scopeChanged": True}
                subscription = current
                self._require_current_inventory_selection(library)
                library.require_snapshot(state)
            progress = subscription_progress(
                subscription, cache.cached_episodes(tmdb_id), present, cache.subscription_schedule(tmdb_id), status,
            )

        missing = progress.missing
        if not refreshed and (missing or progress.complete or subscription.get("reconcile_token")):
            library.require_snapshot(state)
        if not force and not refreshed and progress.complete and not subscription.get("reconcile_token"):
            return {**outcome, "adopted": adopted, "settled": True}

        EpisodeEligibility(self.conn).reconcile(subscription["id"])
        # Preserve the date already chosen by the subscriber for file naming.
        naming = {**subscription, "first_air_date": subscription.get("first_air_date") or first_air_date}
        created_tasks = []
        for season, episode in sorted(missing):
            try:
                task, created = self.store.create_task(naming, season, episode)
            except DeliveryContextError as exc:
                if exc.code not in {"episode_output_not_ready", "identity_inventory_unverified",
                                    "identity_rematch_quality_unverified", "identity_rematch_air_date_pending",
                                    "identity_rematch_execution_evidence"}:
                    raise
                continue
            if created:
                created_tasks.append(task)
        with self.conn:
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = ?, "
                "first_air_date = COALESCE(first_air_date, ?), "
                "poster_path = COALESCE(poster_path, ?), reconcile_token=NULL WHERE id = ? AND reconcile_token IS ?",
                (iso(), first_air_date, poster_path, subscription["id"], subscription.get("reconcile_token")),
            )
        return {**outcome, "created": len(created_tasks), "createdTasks": created_tasks, "adopted": adopted,
                "settled": False, "seasonRetryAt": season_retry_at}

    def _waiting_resource_detail(self, subscription: Dict[str, Any]) -> str:
        return self.search.waiting_detail(subscription)

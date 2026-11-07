from __future__ import annotations
from typing import Callable
import sqlite3
from app.db import SubscriptionRepo
from app.services.tmdb import TMDBClient
import logging
from datetime import timedelta
from typing import Any, Dict, Optional, Set, Tuple
from app.services.runtime_scheduler import next_local_cron as next_local_cron

from app.domain import (
    MissingEpisodeCalculator,
    series_ended,
)
from app.api_utils import tmdb_poster_path
from app.application.pipeline_delivery_context import DeliveryContextError
from app.pipeline_store import PipelineStore, iso, utcnow
from app.services.library_inventory import LibraryInventory
from app.services.episode_identity.inventory_projection import projection_enabled
from app.services.pipeline_transfer import (
    TRANSFER_RECEIVE_MAX_CHECKS as TRANSFER_RECEIVE_MAX_CHECKS,
)
from app.services.pipeline_search import SearchStage
from app.services.episode_eligibility import EpisodeEligibility


logger = logging.getLogger("pipeline.subscriptions")


class SubscriptionReconciliation:
    SETTLED_RECHECK_MAX_AGE = timedelta(days=7)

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
        """Whether this subscription has finished for good.

        A show that stopped airing will not get another episode, so once every
        aired one is on the shelf and no task is still moving, there is nothing
        left for reconciliation to find.  Asking TMDB for the same season list
        every half hour only produces the same answer, and the wall goes on
        promising 「订阅中」 for work that will never happen again.

        Everything here comes from local caches -- no TMDB, PanSou or 115
        request is made -- so this is cheap enough to ask on every pass.  It is
        also self-releasing: lose an episode from the local catalog and the missing set stops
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
        season = int(subscription["season"]) if subscription.get("season") is not None else None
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
            [season] if season is not None else [],
            int(subscription.get("start_episode") or 1),
        )

    async def reconcile_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> Dict[str, int]:
        self.snapshots.require_current()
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
            seasons = (
                [int(subscription["season"])]
                if subscription.get("season") is not None
                else [int(season) for season in details.expected_episodes if int(season) > 0]
            )
            fetched_at = iso()
            for season in seasons:
                cached = self.snapshots.tmdb_season_fetched_at(tmdb_id, season)
                if not cached or utcnow() - cached > timedelta(hours=6):
                    episodes = await self.tmdb.season_episodes(tmdb_id, season)
                    for episode in episodes:
                        episode["fetched_at"] = fetched_at
                    self.snapshots.replace_tmdb_episodes(tmdb_id, episodes)
            present = self.snapshots.present_episodes(tmdb_id)
            EpisodeEligibility(self.conn).reconcile(subscription["id"])
            missing = MissingEpisodeCalculator.calculate(
                self.snapshots.aired_episodes(tmdb_id),
                present,
                seasons,
                int(subscription.get("start_episode") or 1),
            )
            self.snapshots.require_current()  # TMDB I/O may have outlived the scan.
            # Freeze the metadata returned by this reconciliation, rather than
            # the subscription's older, possibly empty naming fields.
            naming_subscription = {
                **subscription,
                "first_air_date": subscription.get("first_air_date") or first_air_date,
            }
            for key in missing:
                try:
                    _, was_created = self.store.create_task(naming_subscription,key.season,key.episode)
                except DeliveryContextError as exc:
                    if exc.code != 'episode_output_not_ready':
                        raise
                    continue  # Partial work coverage must not block its other episodes.
                created += int(was_created)
        # Adoption runs after creation so a task created moments ago for an
        # episode the snapshot already holds is settled in the same pass
        # rather than surviving until the next one.
        from app.application.inventory_reconciliation import adopt_local_assets

        library = self.snapshots.local_reader()
        if subscription['kind'] == 'tv' and projection_enabled(self.conn,tmdb_id):
            from app.file_work import filesystem_work
            from app.services.library_inventory import FilesystemLibrary

            def adopt(own, stop) -> int:
                def checkpoint() -> None:
                    if stop.is_set():
                        raise InterruptedError('identity_inventory_reuse_cancelled')
                reader = FilesystemLibrary(own,library.root_id,library.binding_version,library.configured_path)
                return adopt_local_assets(own,PipelineStore(own),reader,subscription,checkpoint=checkpoint)

            adopted = await filesystem_work(self.conn,lambda:None,adopt)
        else:
            adopted = adopt_local_assets(self.conn,self.store,library,subscription)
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
                "poster_path = COALESCE(poster_path, ?) WHERE id = ?",
                (iso(), first_air_date, poster_path, subscription["id"]),
            )
        # Reconciliation only computes the local missing-media state.  Provider
        # retrieval is initiated explicitly by creation/recovery, new local inventory
        # misses, a manual prewarm, or the conservative 12-hour refresh job.
        return {"created": created, "adopted": adopted, "prewarmQueued": 0, "settled": False}

    def _waiting_resource_detail(self, subscription: Dict[str, Any]) -> str:
        return self.search.waiting_detail(subscription)

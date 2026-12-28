"""Read subscription progress on the connection owned by the current caller."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Dict, List

from app.api_utils import public_poster_url, to_camel
from app.application.delivery_reservation import DeliveryReservationService
from app.application.inventory_reconciliation import subscription_counts
from app.application.pipeline_delivery_context import frozen_episode_output
from app.application.subscription_deliveries import attach_delivery_evidence, current_episode_deliveries
from app.application.subscription_progress import progress_status, schedule_seasons, subscription_progress
from app.config import AppConfig
from app.contracts.episodes import AirState, schedule_state
from app.application.held_transfer import held_file_review
from app.contracts.task_status import (
    can_select_task_candidate, requires_episode_source_review, task_failure_message, task_status_fields,
)
from app.domain import FINISHED_STATE_VALUES, SETTLED_STATE_SQL, subscription_includes_episode, subscription_titles
from app.episode_store import EpisodeCache
from app.pipeline_store.common import _task_dict
from app.pipeline_store.resource_waits import resource_waits
from app.repositories import SubscriptionRepo
from app.security import redact_sensitive
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.gap_activity import episode_activity
from app.services.episode_eligibility import PRE_TRANSFER
from app.services.episode_identity.inventory_projection import catalog_coordinates
from app.services.library_inventory import InventoryUnavailable, LibraryInventory
from app.services.season_alias import SeasonAliasStore, untranslate

if TYPE_CHECKING:
    from app.job_center.read_model import JobReadModel


def task_episode_fields(jobs: JobReadModel, task: Dict[str, Any]) -> Dict[str, Any]:
    state = str(task.get("state") or "")
    function = jobs.pipeline_function(task)
    delivery = task_status_fields(task)
    delivery_held = delivery["deliveryHeld"]
    source_review = requires_episode_source_review(task)
    can_cancel = state in {
        "pending_search", "waiting_resource", "awaiting_selection", "pending_transfer",
        "failed",
    } and not (source_review or delivery_held)
    # 待选源 is the one state that is guaranteed to hold candidates: 等待资源
    # is entered precisely because the catalog matched nothing, so offering
    # 选源 there only ever opened an empty chooser.  That episode gets
    # 重新匹配 instead -- the action that can actually change the situation.
    can_select = can_select_task_candidate(task) and not (
        DeliveryReservationService.requires_manual_reconciliation(task)
    )
    can_research = state == "waiting_resource" and not delivery_held
    # 「一个文件也对不上」是唯一一条能靠人指认文件走出去的失败：包已经完整收在
    # 手里，缺的只是「哪一个是这一集」这个答案。
    can_confirm_file = held_file_review(task) or (
        state == "failed" and task.get("failure_code") in {"file_not_matched", "file_identity_unconfirmed", "file_target_conflict"}
        and not task.get("delivery_hold_reason")
    )
    retryable = bool(task.get("retryable")) and not (
        delivery_held or source_review or DeliveryReservationService.requires_manual_reconciliation(task)
    )
    failure = None
    if task.get("failure_code") or task.get("failure_detail"):
        failure = {
            "code": task.get("failure_code"),
            "message": task_failure_message(task.get("failure_code"), redact_sensitive(str(task.get("failure_detail") or ""))[:500]),
        }
    return {
        "taskId": task["id"],
        "pipelineState": state,
        "function": function,
        "functionLabel": jobs.pipeline_function_label(task),
        **({"deliveryHeld": True,
            "deliveryHoldReason": redact_sensitive(delivery["deliveryHoldReason"])[:500]} if delivery_held else {}),
        "failureStage": task.get("failure_stage"),
        "retryable": retryable,
        "canRetry": retryable,
        "canCancel": can_cancel,
        "canSelectCandidate": can_select,
        "canResearch": can_research,
        "canConfirmFile": can_confirm_file,
        "failure": failure,
    }


class SubscriptionQueries:
    def __init__(self, conn: sqlite3.Connection, config: Callable[[], AppConfig]):
        self.conn = conn
        self.config = config

    def list(
        self, include_archived: bool = False, *, archived_only: bool = False,
    ) -> list[dict[str, Any]]:
        with CatalogQuery(self.conn).snapshot():
            return self._list(include_archived, archived_only)

    def _list(self, include_archived: bool, archived_only: bool) -> List[dict[str, Any]]:
        subscriptions = SubscriptionRepo(self.conn).fetch_all(
            include_archived, archived_only=archived_only,
        )
        if not subscriptions:
            return []
        try:
            library = LibraryInventory(self.conn, self.config).local_reader()
        except InventoryUnavailable as exc:
            return subscription_counts(self.conn, None, subscriptions, inventory_block=exc.public_block())
        return subscription_counts(self.conn, library, subscriptions)

    def history(self, subscription_id: str, offset: int, limit: int) -> dict | None:
        if not SubscriptionRepo(self.conn).get(subscription_id):
            return None
        rows = self.conn.execute(
            f"""SELECT * FROM pipeline_task WHERE subscription_id=? AND history_hidden_at IS NULL
                AND state IN {SETTLED_STATE_SQL} ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?""",
            (subscription_id, limit + 1, offset),
        ).fetchall()
        items = []
        for row in rows[:limit]:
            task = _task_dict(row)
            item = to_camel(task)
            if (output := frozen_episode_output(task)) is not None:
                item["episodeOutput"] = output
            items.append(item)
        return {"items": items, "nextOffset": offset + limit if len(rows) > limit else None}

    def detail(
        self, subscription_id: str, *, jobs: JobReadModel,
        prewarm_state: Callable[[Sequence[str], str, int], dict],
        refresh_state: Callable[[str], dict],
    ) -> dict | None:
        with CatalogQuery(self.conn).snapshot():
            return self._detail(subscription_id, jobs=jobs, prewarm_state=prewarm_state, refresh_state=refresh_state)

    def _detail(
        self, subscription_id: str, *, jobs: JobReadModel,
        prewarm_state: Callable[[Sequence[str], str, int], dict],
        refresh_state: Callable[[str], dict],
    ) -> dict | None:
        subscription = SubscriptionRepo(self.conn).get(subscription_id)
        if not subscription:
            return None
        tasks = [_task_dict(row) for row in self.conn.execute(
            f"""SELECT * FROM pipeline_task WHERE subscription_id=? AND history_hidden_at IS NULL
                AND state NOT IN {SETTLED_STATE_SQL} ORDER BY updated_at DESC,id DESC""", (subscription_id,),
        )]
        tmdb_id = int(subscription["tmdb_id"])
        is_series = subscription["kind"] == "tv"
        episode_cache = EpisodeCache(self.conn)
        manifest = episode_cache.subscription_schedule(tmdb_id) if is_series else None
        cached = episode_cache.cached_episodes(tmdb_id) if is_series else []
        series_status = episode_cache.series_status(tmdb_id) if is_series else None
        inventory_block = None
        previous_present: set[tuple[int, int]] | None = None
        poster = public_poster_url(subscription.get("poster_path"))
        present: set[tuple[int, int]] = set()
        delivery_receipts: dict[tuple[int, int], dict] = {}
        library = None
        try:
            library = LibraryInventory(self.conn, self.config).local_reader()
            if is_series:
                present, delivery_receipts = current_episode_deliveries(
                    self.conn, library, subscription_id, tmdb_id,
                )
            else:
                movie = library.media_by_tmdb(tmdb_id, "movie")
                if movie:
                    present = {(0, 0)}
                    poster = poster or public_poster_url(movie.get("poster_url"))
            if not poster and is_series:
                media = library.media_by_tmdb(tmdb_id, subscription["kind"])
                poster = public_poster_url((media or {}).get("poster_url"))
        except InventoryUnavailable as exc:
            inventory_block = exc.public_block()
            present.clear()
            delivery_receipts.clear()
            if library and exc.reason in {"scan_in_progress", "identity_backfill_pending"}:
                try:
                    key = (subscription["kind"], tmdb_id)
                    _, checked_at, presence, posters = library.previous_subscription_presence({key})
                    inventory_block["lastCompleteAt"] = checked_at
                    previous_present = presence.get(key, set())
                    poster = poster or posters.get(key)
                except InventoryUnavailable as previous_error:
                    inventory_block = previous_error.public_block()
            pending = self.conn.execute(
                """SELECT id FROM job_run WHERE kind='subscription_reconcile' AND target_id=?
                   AND stage='inventory' AND state='waiting_retry' ORDER BY updated_at DESC LIMIT 1""",
                (subscription_id,),
            ).fetchone()
            if pending:
                inventory_block["reconcileJobId"] = f"job:{pending['id']}"
        usable_inventory = inventory_block is None
        has_summary = usable_inventory or previous_present is not None
        # Last-scan counts are descriptive; episodes, receipts and action state
        # below still require the current catalog, not the prior display evidence.
        progress = subscription_progress(subscription, cached, present if previous_present is None else previous_present,
                                         manifest, series_status)
        active_subscription = subscription["enabled"] and subscription["archived_at"] is None and subscription["reconcile_token"] is None
        waits = resource_waits(self.conn, tasks, automatic_search=self.config().resourcePrewarmScope != "disabled") if active_subscription else {}
        seasons = schedule_seasons(manifest)

        def in_scope(key: tuple[int, int]) -> bool:
            return subscription_includes_episode(subscription, key) and (
                not manifest or subscription["season"] is not None or key[0] in seasons
            )

        # 卡片上只写着 S01E155，可这部剧的资源全按 S03E49 命名——为什么某个包能
        # 对上，界面上一个字都看不出来。整部剧的对照一次读出来（5 行），下面 200
        # 集的循环里跑的是纯算术，不再查库。
        applied = (
            SeasonAliasStore(self.conn).applied_map(int(subscription["tmdb_id"]))
            if subscription["kind"] == "tv" else {}
        )

        def alias_rows(season: int, episode: int) -> List[Dict[str, int]]:
            return [
                {"season": alias_season, "episode": alias_episode}
                for alias_season, alias_episode in untranslate(applied, season, episode, aggregate=True)
            ]

        by_key: Dict[tuple, Dict[str, Any]] = {}
        for episode in cached:
            key = (int(episode["season"]), int(episode["episode"]))
            if not in_scope(key):
                continue
            air_state = schedule_state(episode.get("air_date"))
            by_key[key] = {
                "season": key[0], "episode": key[1], "title": episode.get("title"),
                "aliases": alias_rows(key[0], key[1]),
                "airDate": episode.get("air_date"), "aired": air_state == AirState.DUE,
                "airState": air_state.value, "airEvidence": "tmdb_schedule",
                "inventoryState": "unknown" if not usable_inventory else "present" if key in present else "missing",
                "status": "completed" if key in present else (
                    "not_in_library" if air_state == AirState.DUE else
                    "not_aired" if air_state == AirState.SCHEDULED else "air_date_unknown"),
                "taskId": None, "pipelineState": None, "function": None,
                "functionLabel": None, "failureStage": None, "retryable": False,
                "canRetry": False, "canCancel": False, "canSelectCandidate": False,
                "canResearch": False, "canConfirmFile": False, "failure": None,
            }
        movie_task = None
        episode_actions = episode_activity(self.conn, {t["id"]: t.get("transfer_job_id") for t in tasks}) if is_series else {}
        from app.application.subscription_attention import delivery_numbering_warnings, watch_reasons
        reasons = watch_reasons(self.conn, [t["id"] for t in tasks if t["state"] in {"failed", "awaiting_selection"} or t.get("delivery_hold_reason")])
        for task in reversed(tasks):
            key = (int(task["season"]), int(task["episode"]))
            fields = task_episode_fields(jobs, task)
            if reasons.get(task["id"]) == "no_selectable_source":
                fields.update(watchReason="no_selectable_source", canSelectCandidate=False)
            elif task["id"] in reasons:
                fields.update(watchReason=reasons[task["id"]], canCancel=False, canRetry=False, canConfirmFile=False)
                if task.get("failure_code") == "identity_prior_acquisition_requires_reconciliation":
                    fields.update(canSelectCandidate=False, canResearch=False)
            if work := episode_actions.get(task["id"]):
                fields["episodeWork"] = work
            wait = waits.get(task["id"])
            if not active_subscription and (task["state"] in PRE_TRANSFER or task["state"] == "failed"):
                fields.update(canResearch=False, canSelectCandidate=False, canConfirmFile=False, canRetry=False,
                              canCancel=False, watchReason="inactive")
            if not is_series:
                air_state = schedule_state(subscription.get("release_date"))
                movie_task = {
                    "season": 0, "episode": 0, "status": task["state"], **fields,
                    **({"resourceWait": wait} if wait and air_state != AirState.SCHEDULED else {}),
                    "airDate": subscription.get("release_date"), "aired": air_state == AirState.DUE,
                    "airState": air_state.value, "inventoryState": "present" if present else
                        "missing" if usable_inventory else "unknown",
                }
                continue
            if not in_scope(key):
                continue
            row = by_key.setdefault(key, {
                "season": key[0], "episode": key[1], "title": None,
                "aliases": alias_rows(key[0], key[1]),
                "airDate": None, "aired": False, "airState": "unknown",
                "airEvidence": "tmdb_schedule", "inventoryState": "missing" if usable_inventory else "unknown", "status": "air_date_unknown",
                "taskId": None, "pipelineState": None, "function": None,
                "functionLabel": None, "failureStage": None, "retryable": False,
                "canRetry": False, "canCancel": False,
                "canSelectCandidate": False, "canResearch": False,
                "canConfirmFile": False, "failure": None,
            })
            if row["status"] != "completed":
                row.pop("resourceWait", None)
                held_by_schedule = row["airState"] != "due" and task["state"] in PRE_TRANSFER
                if held_by_schedule:
                    fields.update(canRetry=False, canResearch=False, canSelectCandidate=False)
                    row.update(fields)
                else:
                    if wait:
                        fields["resourceWait"] = wait
                    row.update({"status": task["state"], **fields})
        if previous_present is not None:
            for key, row in by_key.items():
                row["previousInventoryState"] = "present" if key in previous_present else "missing"
        if by_key:
            for key, warning in delivery_numbering_warnings(self.conn, tmdb_id).items():
                if key in by_key and key in present:
                    by_key[key]["numberingWarning"] = warning
            outputs = catalog_coordinates(self.conn, requested_tmdb_id=tmdb_id)
            for (season, episode), row in by_key.items():
                coordinate = tmdb_id, season, episode
                output = outputs.get(coordinate)
                if output is not None and output != coordinate:
                    row["episodeOutput"] = {"tmdbId": output[0], "season": output[1], "episode": output[2]}
        delivery_batches = attach_delivery_evidence(by_key, delivery_receipts)
        active = [
            task for task in tasks if task["state"] not in FINISHED_STATE_VALUES
            and not task.get("episode_hold_reason") and not task.get("delivery_hold_reason")
            and (task["state"] not in PRE_TRANSFER or (
                active_subscription and (not is_series or in_scope((task["season"], task["episode"])))
            ))
        ]
        initial_reconcile = self.conn.execute(
            """SELECT state FROM job_run WHERE kind='subscription_reconcile'
               AND source='subscription' AND target_id=? ORDER BY created_at,id LIMIT 1""",
            (subscription_id,),
        ).fetchone()
        subscription.pop("reconcile_token", None)
        return {
            **to_camel(subscription), "posterURL": poster,
            "status": progress_status(subscription["kind"], progress) if has_summary else None,
            "inventoryState": "current" if usable_inventory else "previous" if previous_present is not None else "unavailable",
            **({"inventoryBlock": inventory_block} if inventory_block else {}),
            "tasks": to_camel(tasks), "movieTask": movie_task,
            "episodes": [by_key[key] for key in sorted(by_key)],
            **({"deliveryBatches": delivery_batches} if delivery_batches else {}),
            "activeTaskCount": len(active),
            **({"initialReconcileState": initial_reconcile["state"]} if initial_reconcile else {}),
            "expectedCount": len(progress.expected),
            "presentCount": len(progress.expected & progress.present) if has_summary else None,
            "missingCount": len(progress.missing) if has_summary else None,
            "prewarm": prewarm_state(
                subscription_titles(subscription),
                subscription["kind"], int(subscription.get("season") or 0),
            ),
            "resourceRefresh": to_camel(
                refresh_state(subscription_id)
            ),
        }

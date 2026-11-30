import json
import logging
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.api_utils import public_poster_url, redacted_http_error, to_camel
from app.application.subscription_commands import SubscriptionConflict
from app.application.subscription_progress import progress_status, schedule_seasons, subscription_progress
from app.episode_store import EpisodeCache
from app.application.delivery_reservation import DeliveryReservationService
from app.application.subscriptions import (
    SubscriptionAlreadyExists,
    SubscriptionNotFound, SubscriptionValidationError,
)
from app.contracts.subscriptions import SubscriptionCommand
from app.contracts.task_status import can_select_task_candidate, requires_episode_source_review, task_failure_message
from app.contracts.api_console import (
    AsyncJobAccepted,
    EpisodeMappingOverview,
    EpisodeMappingRejectResult,
    PackCommitResult,
    PackScanDetail,
    PackScanResumeResponse,
    StatusResult,
    SubscriptionCreateResult,
    SubscriptionRestoreResult,
    TmdbSiblingsResponse,
    TmdbSiblingUpdateResult,
)
from app.contracts.api_responses import SubscriptionListItem, SubscriptionDetail, SubscriptionHistory
from app.contracts.episodes import AirState, schedule_state
from app.services.episode_eligibility import PRE_TRANSFER
from app.domain import FINISHED_STATE_VALUES, SETTLED_STATE_SQL, subscription_includes_episode
from app.pipeline_store import TransferAlreadySubmittedError
from app.pipeline_store_common import _task_dict
from app.services.library_inventory import InventoryUnavailable
from app.job_center.store import JobStore
from app.resource_catalog import ResourceCatalog
from app.security import redact_sensitive
from app.services.season_alias import (
    AliasRuleStore,
    SeasonAliasStore,
    SiblingStore,
    alias_basis,
    alias_same_as,
    counts_the_same_episodes,
    family_marker,
    sibling_seasons,
    untranslate,
)


logger = logging.getLogger("product")  # 日志名沿用拆分前的 "product"：这次只是搬文件，日志输出不跟着变。


def _task_episode_fields(services: Any, task: Dict[str, Any]) -> Dict[str, Any]:
    state = str(task.get("state") or "")
    function = services.job_read_model.pipeline_function(task)
    source_review = requires_episode_source_review(task)
    can_cancel = state in {
        "pending_search", "waiting_resource", "awaiting_selection", "pending_transfer",
        "failed",
    } and not source_review
    # 待选源 is the one state that is guaranteed to hold candidates: 等待资源
    # is entered precisely because the catalog matched nothing, so offering
    # 选源 there only ever opened an empty chooser.  That episode gets
    # 重新匹配 instead -- the action that can actually change the situation.
    can_select = can_select_task_candidate(task) and not (
        DeliveryReservationService.requires_manual_reconciliation(task)
    )
    can_research = state == "waiting_resource"
    # 「一个文件也对不上」是唯一一条能靠人指认文件走出去的失败：包已经完整收在
    # 手里，缺的只是「哪一个是这一集」这个答案。
    can_confirm_file = (
        state == "failed" and task.get("failure_code") == "file_not_matched"
    )
    retryable = bool(task.get("retryable")) and not (
        DeliveryReservationService.requires_manual_reconciliation(task)
    )
    if source_review and not task.get("delivery_hold_reason"):
        retryable = False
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
        "functionLabel": services.job_read_model.pipeline_function_label(task),
        "failureStage": task.get("failure_stage"),
        "retryable": retryable,
        "canRetry": retryable,
        "canCancel": can_cancel,
        "canSelectCandidate": can_select,
        "canResearch": can_research,
        "canConfirmFile": can_confirm_file,
        "failure": failure,
    }


def _mapping_seasons(
    store: "SeasonAliasStore", tmdb_id: int, source_tmdb_id: int,
) -> List[int]:
    """这个 TMDB 条目算出了哪些季号对照。

    ``source_tmdb_id`` 传本订阅自己的号，问的是本剧剧集组算出的那一批——库里
    ``source_tmdb_id`` 对它们记的是 NULL，界面上它们挂在第一行「本订阅」底下。

    不挑应用状态：唯一的调用点是「这是错的」，推翻要连已经生效的一起。已经标记为
    错误的一律不在其中——那是人的结论，重新映射才能推翻。
    """

    seasons = []
    own = source_tmdb_id == tmdb_id
    for row in store.list_for(tmdb_id):
        source = row["source_tmdb_id"]
        belongs = source is None if own else (
            source is not None and int(source) == source_tmdb_id
        )
        if not belongs or row["state"] == "rejected":
            continue
        seasons.append(int(row["publisher_season"]))
    return sorted(set(seasons))


def _alias_view(
    rows: List[Dict[str, Any]], sibling_names: Optional[Dict[int, str]] = None,
    effective: Optional[set[int]] = None,
) -> Dict[str, Any]:
    """一条对照在界面上剩下的全部内容：**它是谁算的、现在算不算数。**

    「第 2 季 → TMDB 第 1 季第 53 集起（54 集）」那种话是词典的内部结构，映射完
    才产生，供翻译时查。界面上一行是一个 TMDB 条目，人说的是「按它的编号来」，
    一个状态、一次点击——落点、证据、分了几段，一个字都不该传上去让人琢磨。

    一个季号可能占好几行（一行一段），状态是整条对照共有的，取第一段的就够。

    ``reason`` 只在**没生效**时给：那一行写的是「没能算出映射」，人有权知道为什么
    ——「另一个方案也只差 3 天，两个都说得通」。已经生效的行不需要理由，那又会变成
    请人琢磨词典的内部长相。

    本订阅名下的给 ``basis``：它是按哪条规则来的（TMDB 剧集组「分季」、季标签只是
    装饰……）——本订阅那一行要说清这部剧的第二套编号是什么。``sameAs`` 是人映射过、
    算出来和它一模一样的同族条目，那几行显示「与本订阅剧集组一致」。
    """

    head = rows[0]
    source_tmdb_id = head.get("source_tmdb_id")
    applied = bool(head["applied_at"]) and (effective is None or int(head["publisher_season"]) in effective)
    reason = None
    if not applied:
        try:
            reason = json.loads(head.get("evidence_json") or "{}").get("reason")
        except (TypeError, ValueError):
            reason = None
        if head["applied_at"]:
            reason = "编号证据已失效，等待重新核对"
    return {
        "publisherSeason": int(head["publisher_season"]),
        "sourceTmdbId": int(source_tmdb_id) if source_tmdb_id else None,
        "sourceTitle": (sibling_names or {}).get(int(source_tmdb_id)) if source_tmdb_id else None,
        "state": "pending" if head["applied_at"] and not applied else head["state"],
        "applied": applied,
        "reason": reason,
        "basis": alias_basis(head),
        "sameAs": alias_same_as(head),
    }


def _sibling_view(row: Dict[str, Any]) -> Dict[str, Any]:
    """同一部剧在 TMDB 上的另一个条目，和它现在算不算数。

    ``seasons`` 和 ``posterURL`` 是给人看的：三条同名的《一念永恒》摆在弹窗里，
    海报是唯一能一眼分开它们的东西，而「共四季 · S01E52/S02E54/…」挨着本订阅的
    「共一季 · S01E200」，编号差在哪自己就跳出来了。两列都可能是空的——v67 之前
    存下的条目没有它们，下一次探测才补得上。
    """

    seasons = sibling_seasons(row.get("seasons_json"))
    return {
        "tmdbId": int(row["sibling_tmdb_id"]),
        "title": row["title"],
        "originalTitle": row.get("original_title"),
        "firstAirDate": row.get("first_air_date"),
        "marker": row.get("marker") or "",
        "state": row["state"],
        "source": row["source"],
        "seasons": seasons,
        "seasonCount": len(seasons) or None,
        "posterURL": public_poster_url(row.get("poster_path")),
        # 进得了名单不等于配当日期表：合集篇把好几集压成一集，番外是另一个故事，
        # 它们的集号和本剧对不上，只能用来挡资源。
        "usedForDates": bool(
            row["state"] == "duplicate"
            or row["source"] == "manual"
            or counts_the_same_episodes(row.get("marker") or "")
        ),
    }


def _alias_groups(rows: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(int(row["publisher_season"]), []).append(row)
    return [grouped[season] for season in sorted(grouped)]


class SubscriptionCreate(BaseModel):
    title: str
    originalTitle: Optional[str] = None
    tmdbId: int = Field(gt=0, le=2**63-1)
    # 0 是特别篇，负数没有意义。
    season: Optional[int] = Field(default=None, ge=0, le=2**63-1)
    kind: str
    category: Optional[str] = None
    aliases: str = ""
    posterPath: Optional[str] = None
    releaseDate: Optional[str] = None
    firstAirDate: Optional[str] = None
    startEpisode: int = Field(default=1, ge=1, le=2**63-1)
    resolution: Optional[str] = None
    quality: Optional[str] = None


class SubscriptionUpdate(BaseModel):
    enabled: Optional[bool] = None
    season: Optional[int] = Field(default=None, ge=0, le=2**63-1)
    wholeSeries: Optional[bool] = None
    startEpisode: Optional[int] = Field(default=None, ge=1, le=2**63-1)
    category: Optional[str] = None
    aliases: Optional[str] = None
    resolution: Optional[str] = None
    quality: Optional[str] = None


class SiblingAdd(BaseModel):
    tmdbId: int = Field(gt=0, le=2**63-1)


class SiblingState(BaseModel):
    state: str


class AliasGroupChoice(BaseModel):
    # 空表示「不用剧集组」。
    groupId: Optional[str] = None


class PackScan(BaseModel):
    url: str


class PackSelection(BaseModel):
    taskId: str
    fileId: str
    fileName: Optional[str] = None


class PackCommit(BaseModel):
    url: str
    selections: List[PackSelection]


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    def subscription_poster(subscription: Dict[str, Any]) -> Optional[str]:
        """The TMDB artwork if the row has it, otherwise 播放器's own.

        ``poster_path`` is only filled in for subscriptions created from a TMDB
        search; one created from the library page, or before that column
        existed, has nothing.  A list row could carry that gap quietly behind a
        44px thumbnail -- a wall of posters cannot -- so fall back to the image
        播放器 already holds for the same TMDB id.  Display only: the column
        still holds TMDB paths and nothing else.
        """
        poster = public_poster_url(subscription.get("poster_path"))
        if poster:
            return poster
        tmdb_id = subscription.get("tmdb_id")
        if not tmdb_id:
            return None
        media = services.library().media_by_tmdb(
            int(tmdb_id), subscription.get("kind")
        )
        return public_poster_url((media or {}).get("poster_url"))

    @router.get("/subscriptions", response_model=list[SubscriptionListItem], response_model_exclude_unset=True)
    async def subscriptions(includeArchived: bool = Query(False), archivedOnly: bool = Query(False)):
        result = []
        for subscription in services.subscription_queries().list(includeArchived, archived_only=archivedOnly):
            item = to_camel(subscription)
            item.pop("reconcileToken", None)
            item.update(
                posterURL=public_poster_url(subscription.get("poster_path")) or subscription["inventory_poster_url"],
                status=subscription["progress_status"], taskCount=subscription["task_count"],
                activeTaskCount=subscription["active_count"], missingCount=subscription["missing_count"],
            )
            for key in ("progressStatus", "inventoryPosterUrl", "inventorySeriesStatus", "moviePresent", "activeCount"):
                item.pop(key, None)
            result.append(item)
        return result

    @router.get("/subscriptions/{subscription_id}", response_model=SubscriptionDetail, response_model_exclude_unset=True)
    async def subscription_detail(subscription_id: str):
        subscription = services.db_subscription_repo.get(subscription_id)
        if not subscription:
            raise HTTPException(404, "订阅不存在")
        tasks = [_task_dict(row) for row in services.db_conn.execute(
            f"""SELECT * FROM pipeline_task WHERE subscription_id=? AND history_hidden_at IS NULL
                AND state NOT IN {SETTLED_STATE_SQL} ORDER BY updated_at DESC,id DESC""", (subscription_id,),
        )]
        tmdb_id = int(subscription["tmdb_id"])
        is_series = subscription["kind"] == "tv"
        episode_cache = EpisodeCache(services.db_conn.connection())
        manifest = episode_cache.subscription_schedule(tmdb_id) if is_series else None
        cached = episode_cache.cached_episodes(tmdb_id) if is_series else []
        series_status = episode_cache.series_status(tmdb_id) if is_series else None
        usable_inventory = True
        poster = public_poster_url(subscription.get("poster_path"))
        present = set()
        try:
            library = services.library()
            if is_series:
                present = library.present_episodes(tmdb_id)
            else:
                movie = library.media_by_tmdb(tmdb_id, "movie")
                if movie:
                    present = {(0, 0)}
                    poster = poster or public_poster_url(movie.get("poster_url"))
            if not poster and is_series:
                poster = subscription_poster(subscription)
        except InventoryUnavailable:
            usable_inventory = False
        progress = subscription_progress(subscription, cached, present, manifest, series_status)
        active_subscription = subscription["enabled"] and subscription["archived_at"] is None and subscription["reconcile_token"] is None
        seasons = schedule_seasons(manifest)

        def in_scope(key: tuple[int, int]) -> bool:
            return subscription_includes_episode(subscription, key) and (
                not manifest or subscription["season"] is not None or key[0] in seasons
            )

        # 卡片上只写着 S01E155，可这部剧的资源全按 S03E49 命名——为什么某个包能
        # 对上，界面上一个字都看不出来。整部剧的对照一次读出来（5 行），下面 200
        # 集的循环里跑的是纯算术，不再查库。
        applied = (
            SeasonAliasStore(services.db_conn).applied_map(int(subscription["tmdb_id"]))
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
        for task in reversed(tasks):
            key = (int(task["season"]), int(task["episode"]))
            fields = _task_episode_fields(services, task)
            if not active_subscription and task["state"] in PRE_TRANSFER:
                fields.update(canResearch=False, canSelectCandidate=False)
            if not is_series:
                air_state = schedule_state(subscription.get("release_date"))
                movie_task = {
                    "season": 0, "episode": 0, "status": task["state"], **fields,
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
                held_by_schedule = row["airState"] != "due" and task["state"] in PRE_TRANSFER
                if held_by_schedule:
                    fields.update(canRetry=False, canResearch=False, canSelectCandidate=False)
                    row.update(fields)
                else:
                    row.update({"status": task["state"], **fields})
        active = [
            task for task in tasks if task["state"] not in FINISHED_STATE_VALUES
            and not task.get("episode_hold_reason") and not task.get("delivery_hold_reason")
            and (task["state"] not in PRE_TRANSFER or (
                active_subscription and (not is_series or in_scope((task["season"], task["episode"])))
            ))
        ]
        subscription.pop("reconcile_token", None)
        return {
            **to_camel(subscription), "posterURL": poster,
            "status": progress_status(subscription["kind"], progress) if usable_inventory else None,
            "inventoryState": "current" if usable_inventory else "unavailable",
            "tasks": to_camel(tasks), "movieTask": movie_task,
            "episodes": [by_key[key] for key in sorted(by_key)],
            "activeTaskCount": len(active), "expectedCount": len(progress.expected),
            "presentCount": len(progress.expected & progress.present) if usable_inventory else None,
            "missingCount": len(progress.missing) if usable_inventory else None,
            "prewarm": services.api_pipeline.resources.prewarm_state(
                services.api_pipeline.titles(subscription),
                subscription["kind"], int(subscription.get("season") or 0),
            ),
            "resourceRefresh": to_camel(
                services.api_pipeline.resource_refresh_state(subscription_id)
            ),
        }

    @router.get("/subscriptions/{subscription_id}/history", response_model=SubscriptionHistory, response_model_exclude_unset=True)
    async def subscription_history(subscription_id: str, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
        if not services.db_subscription_repo.get(subscription_id):
            raise HTTPException(404, "订阅不存在")
        rows = services.db_conn.execute(
            f"""SELECT * FROM pipeline_task WHERE subscription_id=? AND history_hidden_at IS NULL
                AND state IN {SETTLED_STATE_SQL} ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?""",
            (subscription_id, limit + 1, offset),
        ).fetchall()
        return {"items": to_camel([_task_dict(row) for row in rows[:limit]]),
                "nextOffset": offset + limit if len(rows) > limit else None}

    async def create_subscription(payload: SubscriptionCreate) -> Dict[str, Any]:
        application = services.subscription_application()
        try:
            result = application.create(SubscriptionCommand(
                title=payload.title, tmdb_id=payload.tmdbId, kind=payload.kind,
                original_title=payload.originalTitle, season=payload.season,
                category=payload.category, aliases=payload.aliases,
                poster_path=payload.posterPath, release_date=payload.releaseDate,
                first_air_date=payload.firstAirDate, start_episode=payload.startEpisode,
                resolution=payload.resolution, quality=payload.quality,
            ))
        except SubscriptionValidationError as exc:
            raise redacted_http_error(400, exc) from exc
        except SubscriptionAlreadyExists as exc:
            raise redacted_http_error(409, exc) from exc
        return {
            **to_camel(result.subscription),
            "restored": result.restored,
            "jobId": result.job_id,
        }

    @router.post("/subscriptions", response_model=SubscriptionCreateResult, response_model_exclude_unset=True)
    async def add_subscription(payload: SubscriptionCreate):
        return await create_subscription(payload)

    @router.post("/library/{item_id}/subscribe", response_model=SubscriptionCreateResult, response_model_exclude_unset=True)
    async def subscribe_library(item_id: str, response: Response):
        media = services.library().media_item(item_id)
        if not media:
            raise HTTPException(404, "媒体项目不存在")
        if media.get("kind") != "tv":
            raise HTTPException(409, "仅剧集支持追更订阅")
        if not media.get("tmdb_id"):
            raise HTTPException(409, "媒体缺少 TMDB ID，无法追更订阅")
        response.status_code = 202
        return await create_subscription(SubscriptionCreate(
            title=media["title"],
            tmdbId=int(media["tmdb_id"]),
            kind="tv",
            category=media.get("category") or "剧集",
            posterPath=media.get("poster_url"),
        ))

    @router.put("/subscriptions/{subscription_id}", response_model=StatusResult, response_model_exclude_unset=True)
    async def update_subscription(subscription_id: str, payload: SubscriptionUpdate):
        try:
            services.subscription_application().update_native(
                subscription_id, payload.model_dump(exclude_unset=True, exclude_none=True),
            )
        except SubscriptionNotFound as exc:
            raise redacted_http_error(404, exc) from exc
        except SubscriptionConflict as exc:
            raise redacted_http_error(409, exc) from exc
        except SubscriptionValidationError as exc:
            raise redacted_http_error(400, exc) from exc
        return {"status": "ok"}

    @router.delete("/subscriptions/{subscription_id}", response_model=StatusResult, response_model_exclude_unset=True)
    async def delete_subscription(subscription_id: str):
        try:
            services.subscription_application().archive(subscription_id)
        except SubscriptionNotFound as exc:
            raise redacted_http_error(404, exc) from exc
        return {"status": "archived"}

    @router.post("/subscriptions/{subscription_id}/restore", response_model=SubscriptionRestoreResult, response_model_exclude_unset=True)
    async def restore_subscription(subscription_id: str):
        try:
            job_id = services.subscription_application().restore(subscription_id)
        except SubscriptionAlreadyExists as exc:
            raise redacted_http_error(409, exc) from exc
        except SubscriptionNotFound as exc:
            raise redacted_http_error(404, exc) from exc
        return {"status": "restored", "jobId": job_id}

    @router.post("/subscriptions/{subscription_id}/reconcile", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def reconcile(subscription_id: str, response: Response):
        item = next((value for value in services.db_subscription_repo.fetch_all() if value["id"] == subscription_id), None)
        if not item:
            raise HTTPException(404, "订阅不存在")
        response.status_code = 202
        return services.api_jobs.enqueue_reconcile(
            subscription_id, "manual"
        )

    @router.post("/subscriptions/{subscription_id}/restart", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def restart_subscription(subscription_id: str, response: Response):
        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all(True)
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        if item.get("archived_at"):
            raise HTTPException(409, "归档订阅无法重新执行，请先恢复")
        if not item.get("enabled"):
            raise HTTPException(409, "暂停订阅无法重新执行，请先恢复追更")
        response.status_code = 202
        return services.api_jobs.enqueue_subscription_restart(subscription_id, "manual")

    @router.post("/subscriptions/{subscription_id}/prewarm", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def prewarm_subscription(subscription_id: str, response: Response):
        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        response.status_code = 202
        return services.api_jobs.enqueue_prewarm(
            subscription_id, "manual", "manual"
        )

    def _subscription_or_404(subscription_id: str) -> Dict[str, Any]:
        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all(True)
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        return item

    def _sibling_names(tmdb_id: int) -> Dict[int, str]:
        return {
            int(row["sibling_tmdb_id"]): str(row["title"] or "")
            for row in SiblingStore(services.db_conn).list_for(int(tmdb_id))
        }

    def _probe_view(subscription_id: str) -> Dict[str, Any]:
        """上一次探测的下落。界面拿它分「没探过」和「探过没差异」。

        ``lastRunAt`` 只认**成功**的那一次：探测炸了不等于「这部剧的编号没差异」，
        照那么说会把一次 TMDB 超时读成一个结论。``state`` 则取最新一条——跑起来
        之后要靠它决定还要不要轮询，排队中和失败都得看得见。

        连接用请求自己的 ``db_conn``，不借 ``job_conn``；``JobStore(conn)`` 就地
        构造在 telegram_bot 里已有先例。
        """

        rows = JobStore(services.db_conn).recent_for_target(
            "season_alias_probe", str(subscription_id), 5,
        )
        succeeded = next((row for row in rows if row["state"] == "succeeded"), None)
        head = rows[0] if rows else None
        return {
            "state": str(head["state"]) if head else None,
            "jobId": str(head["id"]) if head else None,
            "lastRunAt": (
                str(succeeded["completed_at"]) if succeeded and succeeded["completed_at"]
                else None
            ),
        }

    @router.get("/subscriptions/{subscription_id}/season-aliases", response_model=EpisodeMappingOverview, response_model_exclude_unset=True)
    async def season_aliases(subscription_id: str):
        """剧集映射：这部剧的编号落到 TMDB 的哪一套坐标上。

        对照和同族名单是同一件事的两半——``source_tmdb_id`` 就是「这条映射由哪个
        TMDB 条目算出来」，界面按条目分组摆，所以一次给全。分成两个请求还有个更实
        际的毛病：探测跑起来时要轮询，两个 query 各自轮询会互相打架。
        """

        item = _subscription_or_404(subscription_id)
        tmdb_id = int(item["tmdb_id"])
        aliases = SeasonAliasStore(services.db_conn).list_for(tmdb_id)
        effective = set(SeasonAliasStore(services.db_conn).applied_map(tmdb_id))
        names = _sibling_names(tmdb_id)
        catalog = ResourceCatalog(services.db_conn)
        siblings = SiblingStore(services.db_conn).list_for(tmdb_id)
        # 本订阅自己的季集结构，从本地集表读，**不打 TMDB**：这是个每次开弹窗都
        # 会走的读接口，为一行说明文字打外网请求不值当。同族那几行摆的是同一个
        # 形状，两边挨着看才看得出差异。
        lengths = catalog.tmdb_season_lengths(tmdb_id)
        rules = AliasRuleStore(services.db_conn)
        rule = rules.get(tmdb_id) or {}
        return {
            "aliases": [_alias_view(rows, names, effective) for rows in _alias_groups(aliases)],
            "siblings": [_sibling_view(row) for row in siblings],
            "self": {
                "tmdbId": tmdb_id,
                "title": item["title"],
                "seasons": [
                    {"season": season, "episodeCount": lengths[season]}
                    for season in sorted(lengths)
                ],
                "seasonCount": len(lengths) or None,
                # 剧集组选项是上一次探测存下的，读接口照样不打 TMDB。
                "groups": rules.groups(tmdb_id),
                "groupId": rule.get("group_id") or None,
                "groupChosenBy": rule.get("chosen_by") or None,
                "groupReason": rule.get("reason") or None,
            },
            # 资源声称、而这部剧现在**翻不动**的发布组季号。它非空就说明库里压着
            # 一批对不上号的资源，等的正是人进来指一个条目——详情页那一行照它亮。
            "pendingSeasons": catalog.pending_publisher_seasons(item),
            "probe": _probe_view(subscription_id),
        }

    @router.post("/subscriptions/{subscription_id}/season-aliases/probe", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def probe_season_aliases(subscription_id: str, response: Response):
        _subscription_or_404(subscription_id)
        response.status_code = 202
        return services.api_jobs.enqueue_season_alias_probe(subscription_id, "manual")

    @router.post("/subscriptions/{subscription_id}/season-aliases/group", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def choose_season_alias_group(
        subscription_id: str, payload: AliasGroupChoice, response: Response,
    ):
        """人指定这部剧用哪个剧集组当第二套编号，或者不用。

        选完排一次「重新探测」：按旧组写下的别名要撤、新组的要写，都是那个作业的
        活。选项只认上一次探测看到的组——一个不在名单里的 id 多半是界面过期了。
        """

        item = _subscription_or_404(subscription_id)
        if str(item.get("kind") or "tv") != "tv":
            raise HTTPException(400, "只有剧集需要季号映射")
        tmdb_id = int(item["tmdb_id"])
        rules = AliasRuleStore(services.db_conn)
        group_id = (payload.groupId or "").strip() or None
        if group_id and group_id not in {str(group["id"]) for group in rules.groups(tmdb_id)}:
            raise HTTPException(404, "这个剧集组不在上一次探测看到的名单里，请先重新探测")
        rules.choose(
            tmdb_id, group_id, "user", "你选的剧集组" if group_id else "你选了不用剧集组",
        )
        response.status_code = 202
        return services.api_jobs.enqueue_season_alias_probe(subscription_id, "manual")

    @router.post("/subscriptions/{subscription_id}/episode-mapping/{source_tmdb_id}/reject", response_model=EpisodeMappingRejectResult, response_model_exclude_unset=True)
    async def reject_episode_mapping(subscription_id: str, source_tmdb_id: Annotated[int, Field(gt=0, le=2**63-1)]):
        """推翻整个条目的编号对照。应用过的要连覆盖一起退回去。"""

        item = _subscription_or_404(subscription_id)
        store = SeasonAliasStore(services.db_conn)
        tmdb_id = int(item["tmdb_id"])
        seasons = _mapping_seasons(store, tmdb_id, source_tmdb_id)
        if not seasons:
            raise HTTPException(404, "这个条目没有编号对照")
        was_applied = any(
            row["applied_at"] for row in store.list_for(tmdb_id)
            if int(row["publisher_season"]) in set(seasons)
        )
        for season in seasons:
            store.reject(tmdb_id, season)
        if was_applied:
            ResourceCatalog(services.db_conn).classify_for_subscription(item)
        return {"rejectedCount": len(seasons)}

    @router.get("/subscriptions/{subscription_id}/tmdb-siblings", response_model=TmdbSiblingsResponse, response_model_exclude_unset=True)
    async def tmdb_siblings(subscription_id: str):
        """TMDB 上同一部剧的其它条目。名单由探测作业搜出来，状态归人管。"""

        item = _subscription_or_404(subscription_id)
        rows = SiblingStore(services.db_conn).list_for(int(item["tmdb_id"]))
        return {"siblings": [_sibling_view(row) for row in rows]}

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings", response_model=TmdbSiblingsResponse, response_model_exclude_unset=True)
    async def add_tmdb_sibling(subscription_id: str, payload: SiblingAdd):
        """手工把一个 TMDB ID 加进同族名单。

        自动搜靠的是名字，而换了主名的兄弟（《斩神 第2季》之于《斩神之凡尘神域》）
        未必搜得出来。这是那种情况唯一的入口——加进来仍然默认不绑。
        """

        item = _subscription_or_404(subscription_id)
        tmdb_id = int(item["tmdb_id"])
        if int(payload.tmdbId) == tmdb_id:
            raise HTTPException(400, "这就是订阅自己的 TMDB ID")
        if not services.tmdb_client:
            raise HTTPException(400, "TMDB API Key 未配置")
        try:
            detail = await services.tmdb_client.media_details("tv", int(payload.tmdbId))
        except Exception as error:  # noqa: BLE001 - 打错一个数字不该是 500
            # ``media_details`` 一路 ``raise_for_status``，查不到就是 404 异常。而这
            # 是整个功能的主路——换了主名的兄弟（《斩神 第2季》之于《斩神之凡尘
            # 神域》）搜不出来，只能手工粘号，粘错一位是常事。顺带这条异常的
            # ``str()`` 里带着完整请求 URL（含 ``api_key=``），**绝不能原样回给前端**。
            logger.warning("同族条目 %s 查不到", int(payload.tmdbId), exc_info=True)
            raise HTTPException(400, "TMDB 上查不到这个剧集 ID") from error
        store = SiblingStore(services.db_conn)
        store.upsert_many(tmdb_id, [{
            "sibling_tmdb_id": int(payload.tmdbId),
            "title": detail.get("title") or "",
            "original_title": detail.get("originalTitle"),
            "first_air_date": detail.get("releaseDate"),
            # 这条路本来就拉了 ``media_details``，海报和季集结构白给，别丢。
            "poster_path": detail.get("posterPath"),
            "seasons": detail.get("seasons") or [],
            "marker": family_marker(str(detail.get("title") or "")),
        }], source="manual")
        rows = store.list_for(tmdb_id)
        return {"siblings": [_sibling_view(row) for row in rows]}

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings/{sibling_tmdb_id}/map", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def map_from_tmdb_sibling(
        subscription_id: str, sibling_tmdb_id: Annotated[int, Field(gt=0, le=2**63-1)], response: Response,
    ):
        """按这个同族条目的编号，算出本订阅的映射。

        和「重新探测」是两条路：探测要在剧集组、绝对编号、几个同族条目之间挑一个，
        所以过 ``decide`` 的三道判据；这里人已经指定了出处，剩下的只是对撞。**算完
        直接生效**：你点这个按钮说的就是「按它的编号来」，再问一遍是把同一个意图拆
        成两次点击。

        每一行都有这个按钮，``duplicate`` 也有：放行说的是「它的资源归不归本订阅」，
        映射说的是「拿它的编号当翻译词典」，两回事。
        """

        item = _subscription_or_404(subscription_id)
        if str(item.get("kind") or "tv") != "tv":
            raise HTTPException(400, "只有剧集需要季号映射")
        rows = SiblingStore(services.db_conn).list_for(int(item["tmdb_id"]))
        if not any(int(row["sibling_tmdb_id"]) == sibling_tmdb_id for row in rows):
            raise HTTPException(404, "同族条目不在名单里")
        response.status_code = 202
        return services.api_jobs.enqueue_season_alias_probe(
            subscription_id, "manual", sibling_tmdb_id=sibling_tmdb_id,
        )

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings/{sibling_tmdb_id}", response_model=TmdbSiblingUpdateResult, response_model_exclude_unset=True)
    async def set_tmdb_sibling_state(
        subscription_id: str, sibling_tmdb_id: Annotated[int, Field(gt=0, le=2**63-1)], payload: SiblingState,
    ):
        """放行或拦截一个同族条目。改完立刻重判绑定，界面上马上看得到差别。"""

        if payload.state not in {"blocked", "allowed", "duplicate"}:
            raise HTTPException(400, "不认识的状态")
        item = _subscription_or_404(subscription_id)
        store = SiblingStore(services.db_conn)
        updated = store.set_state(
            int(item["tmdb_id"]), sibling_tmdb_id, payload.state
        )
        if not updated:
            raise HTTPException(404, "同族条目不在名单里")
        ResourceCatalog(services.db_conn).classify_for_subscription(item)
        return {"sibling": _sibling_view(updated)}

    @router.post("/subscriptions/{subscription_id}/pack/scan", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def scan_pack(subscription_id: str, payload: PackScan, response: Response):
        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        url = payload.url.strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "请填写 115 分享链接")
        if not services.api_pipeline.manual_pack_gaps(subscription_id):
            raise HTTPException(409, "这部作品当前没有等待资源的集，不需要补集")
        response.status_code = 202
        return services.api_jobs.enqueue_share_scan(subscription_id, url, "manual")

    @router.get("/subscriptions/{subscription_id}/pack/scan", response_model=PackScanResumeResponse, response_model_exclude_unset=True)
    async def resumable_pack_scan(subscription_id: str):
        """上一次扫描还剩下什么可挑，没有就回 null。"""

        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        return {"scan": services.job_read_model.resumable_pack_scan(subscription_id)}

    @router.get("/subscriptions/{subscription_id}/pack/scan/{job_id}", response_model=PackScanDetail, response_model_exclude_unset=True)
    async def pack_scan_result(subscription_id: str, job_id: str):
        try:
            return services.job_read_model.pack_scan(job_id, subscription_id)
        except KeyError:
            raise HTTPException(404, "扫描作业不存在") from None

    @router.post("/subscriptions/{subscription_id}/pack/commit", response_model=PackCommitResult, response_model_exclude_unset=True)
    async def commit_pack(subscription_id: str, payload: PackCommit):
        item = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if value["id"] == subscription_id
            ),
            None,
        )
        if not item:
            raise HTTPException(404, "订阅不存在")
        try:
            return services.api_pipeline.commit_manual_pack(
                subscription_id, payload.url.strip(),
                [selection.model_dump() for selection in payload.selections],
            )
        except TransferAlreadySubmittedError as exc:
            raise redacted_http_error(409, exc) from None
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    return router

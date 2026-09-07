import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from croniter import croniter
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from app.api_utils import public_poster_url, tmdb_poster_path, to_camel
from app.domain import (
    FINISHED_STATE_VALUES, SETTLED_STATE_VALUES, library_snapshot_status,
    library_status,
)
from app.pipeline_store import PipelineStore, TransferAlreadySubmittedError
from app.job_center.operations import OPERATIONS_BY_ID, Operation
from app.job_center.store import JobStore
from app.resource_catalog import ResourceCatalog
from app.security import redact_sensitive
from app.services.season_alias import (
    SeasonAliasStore,
    SiblingStore,
    counts_the_same_episodes,
    family_marker,
    sibling_seasons,
)

logger = logging.getLogger("product")


def _validate_preferences(resolution: Optional[str], quality: Optional[str]) -> None:
    if resolution not in {None, "", "4K", "1080p", "720p"}:
        raise HTTPException(400, "不支持的分辨率偏好")
    if quality:
        allowed = {"Dolby Vision", "HDR", "HEVC", "AVC", "SDR"}
        requested = {
            part.strip() for part in quality.replace("，", ",").split(",") if part.strip()
        }
        if not requested <= allowed:
            raise HTTPException(400, "不支持的质量偏好")


def _task_episode_fields(services: Any, task: Dict[str, Any]) -> Dict[str, Any]:
    state = str(task.get("state") or "")
    function = services.job_read_model.pipeline_function(task)
    can_cancel = state in {
        "pending_search", "waiting_resource", "awaiting_selection", "pending_transfer",
        "failed",
    }
    # 待选源 is the one state that is guaranteed to hold candidates: 等待资源
    # is entered precisely because the catalog matched nothing, so offering
    # 选源 there only ever opened an empty chooser.  That episode gets
    # 重新匹配 instead -- the action that can actually change the situation.
    can_select = state == "awaiting_selection"
    can_research = state == "waiting_resource"
    # 「一个文件也对不上」是唯一一条能靠人指认文件走出去的失败：包已经完整收在
    # 手里，缺的只是「哪一个是这一集」这个答案。
    can_confirm_file = (
        state == "failed" and task.get("failure_code") == "file_not_matched"
    )
    failure = None
    if task.get("failure_code") or task.get("failure_detail"):
        failure = {
            "code": task.get("failure_code"),
            "message": redact_sensitive(str(task.get("failure_detail") or ""))[:500],
        }
    return {
        "taskId": task["id"],
        "pipelineState": state,
        "function": function,
        "functionLabel": services.job_read_model.pipeline_function_label(task),
        "failureStage": task.get("failure_stage"),
        "retryable": bool(task.get("retryable")),
        "canRetry": bool(task.get("retryable")),
        "canCancel": can_cancel,
        "canSelectCandidate": can_select,
        "canResearch": can_research,
        "canConfirmFile": can_confirm_file,
        "failure": failure,
    }


def _library_context(services: Any, item: Dict[str, Any]) -> Dict[str, Any]:
    tmdb_id = item.get("tmdb_id")
    if item.get("kind") == "movie" or not tmdb_id:
        return {
            "status": "complete" if item.get("kind") == "movie" else "in_library",
            "presentEpisodeCount": 0,
            "expectedEpisodeCount": 0,
            "expectedEpisodeCountKnown": False,
            "missingEpisodeCount": 0,
            "activeTaskCount": 0,
            "subscriptionTracked": False,
            "latestEpisodeSeason": None,
            "latestEpisodeNumber": None,
            "latestEpisodeSource": None,
            "expected": None,
            "tasks": [],
        }

    snapshots = services.pipeline.snapshots
    present = snapshots.present_episodes(int(tmdb_id))
    subscriptions = [
        sub for sub in services.db_subscription_repo.fetch_all()
        if sub.get("kind") == "tv"
        and int(sub.get("tmdb_id") or 0) == int(tmdb_id)
    ]
    tasks = services.pipeline.store.tasks_for_media(int(tmdb_id))
    active = [task for task in tasks if task["state"] not in FINISHED_STATE_VALUES]
    expected: Optional[set[tuple[int, int]]] = None
    if subscriptions:
        expected = set()
        aired = snapshots.aired_episodes(int(tmdb_id))
        for sub in subscriptions:
            season = sub.get("season")
            start = max(1, int(sub.get("start_episode") or 1))
            expected.update(
                (s, e) for s, e in aired
                if (not season or s == int(season)) and e >= start
            )
    missing = set() if expected is None else expected - present
    latest = snapshots.latest_episode(int(tmdb_id))
    return {
        "status": library_snapshot_status(
            item["kind"], present, expected, snapshots.series_status(int(tmdb_id))
        ),
        "presentEpisodeCount": len(present),
        "expectedEpisodeCount": 0 if expected is None else len(expected),
        "expectedEpisodeCountKnown": bool(expected),
        "missingEpisodeCount": len(missing),
        "activeTaskCount": len(active),
        "subscriptionTracked": bool(subscriptions),
        "latestEpisodeSeason": latest["season"] if latest else None,
        "latestEpisodeNumber": latest["episode"] if latest else None,
        "latestEpisodeSource": latest["source"] if latest else None,
        "expected": expected,
        "tasks": tasks,
    }


def _episode_rows(services: Any, item: Dict[str, Any], context: Dict[str, Any]) -> List[Dict[str, Any]]:
    tmdb_id = item.get("tmdb_id")
    if item.get("kind") != "tv":
        return []
    emby_episodes = services.pipeline.snapshots.episodes_for_item(item)
    cached = services.pipeline.snapshots.cached_episodes(int(tmdb_id)) if tmdb_id else []
    by_key: Dict[tuple, Dict[str, Any]] = {}
    for episode in cached:
        key = (int(episode["season"]), int(episode["episode"]))
        by_key[key] = {
            "season": key[0], "episode": key[1], "title": episode.get("title"),
            "airDate": episode.get("air_date"), "aired": bool(episode.get("aired")),
            "status": "not_in_library" if episode.get("aired") else "not_aired",
            "embyItemId": None, "taskId": None,
        }
    for episode in emby_episodes:
        key = (int(episode["season"]), int(episode["episode"]))
        row = by_key.setdefault(key, {
            "season": key[0], "episode": key[1], "title": episode.get("title"),
            "airDate": None, "aired": True, "taskId": None,
        })
        row.update({
            "title": episode.get("title") or row.get("title"),
            "status": "completed", "embyItemId": episode.get("emby_item_id"),
        })
    for task in reversed(context["tasks"]):
        if task.get("season") is None or task.get("episode") is None:
            continue
        key = (int(task["season"]), int(task["episode"]))
        row = by_key.setdefault(key, {
            "season": key[0], "episode": key[1], "title": None,
            "airDate": None, "aired": True, "status": "not_in_library",
            "embyItemId": None,
        })
        if row.get("status") != "completed" and task["state"] not in {"cancelled", "completed"}:
            row["status"] = task["state"]
            row["taskId"] = task["id"]
    return [by_key[key] for key in sorted(by_key)]


def _prewarm_for_media(services: Any, item: Dict[str, Any]) -> Dict[str, Any]:
    tmdb_id = item.get("tmdb_id")
    subscription = next(
        (
            value for value in services.db_subscription_repo.fetch_all()
            if tmdb_id and int(value.get("tmdb_id") or 0) == int(tmdb_id)
        ),
        None,
    )
    if not subscription:
        return {"status": "untracked", "lastCompletedAt": None, "resultCount": 0}
    return services.pipeline.resources.prewarm_state(
        services.pipeline._titles(subscription), subscription["kind"],
        int(subscription.get("season") or 0),
    )


def _segment_view(row: Dict[str, Any]) -> Dict[str, Any]:
    span = row["episode_span"]
    start = int(row["publisher_episode_from"])
    return {
        "publisherFrom": start,
        "publisherTo": start + int(span) - 1 if span else None,
        "tmdbSeason": int(row["tmdb_season"]),
        "tmdbEpisodeFrom": int(row["episode_offset"]) + start,
        "episodeSpan": int(span) if span else None,
    }


def _alias_summary(publisher_season: int, segments: List[Dict[str, Any]]) -> str:
    """一句话说清这一季翻成什么。跨季的对照要把分段一段段摆出来。"""

    def landing(segment: Dict[str, Any]) -> str:
        return (
            f"TMDB 第 {segment['tmdbSeason']} 季第 {segment['tmdbEpisodeFrom']} 集起"
        )

    head = f"发布组第 {publisher_season} 季"
    if len(segments) == 1 and segments[0]["publisherFrom"] == 1:
        span = segments[0]["episodeSpan"]
        return f"{head} → {landing(segments[0])}" + (f"（{span} 集）" if span else "")
    parts = []
    for segment in segments:
        end = segment["publisherTo"]
        source = (
            f"第 {segment['publisherFrom']}–{end} 集" if end
            else f"第 {segment['publisherFrom']} 集起"
        )
        parts.append(f"{source} → {landing(segment)}")
    return f"{head}：" + "；".join(parts)


def _alias_view(
    rows: List[Dict[str, Any]], sibling_names: Optional[Dict[int, str]] = None,
) -> Dict[str, Any]:
    """一个发布组季号的对照：翻成什么，凭什么，现在算不算数。

    一个季号可能占好几行（一行一段），证据和状态是整条对照共有的，所以
    取第一段的就够；``segments`` 才是逐段的落点。
    """

    head = rows[0]
    try:
        evidence = json.loads(head.get("evidence_json") or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        evidence = {}
    publisher_season = int(head["publisher_season"])
    segments = [_segment_view(row) for row in rows]
    source_tmdb_id = head.get("source_tmdb_id")
    return {
        "publisherSeason": publisher_season,
        "sourceTmdbId": int(source_tmdb_id) if source_tmdb_id else None,
        "sourceTitle": (sibling_names or {}).get(int(source_tmdb_id)) if source_tmdb_id else None,
        "segments": segments,
        "state": head["state"],
        "applied": bool(head["applied_at"]),
        "source": head["source"],
        "summary": _alias_summary(publisher_season, segments),
        "reason": evidence.get("reason"),
        "basis": evidence.get("label"),
        "matches": evidence.get("matches") or [],
        "alternatives": evidence.get("alternatives") or [],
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
    tmdbId: int
    season: Optional[int] = None
    kind: str
    category: Optional[str] = None
    aliases: str = ""
    posterPath: Optional[str] = None
    releaseDate: Optional[str] = None
    firstAirDate: Optional[str] = None
    startEpisode: int = 1
    resolution: Optional[str] = None
    quality: Optional[str] = None


class SubscriptionUpdate(BaseModel):
    enabled: Optional[bool] = None
    season: Optional[int] = None
    startEpisode: Optional[int] = None
    category: Optional[str] = None
    aliases: Optional[str] = None
    resolution: Optional[str] = None
    quality: Optional[str] = None


class SiblingAdd(BaseModel):
    tmdbId: int


class SiblingState(BaseModel):
    state: str


class SelectCandidate(BaseModel):
    candidateId: str
    force: bool = False


class ConfirmTransferFile(BaseModel):
    fileId: str


class BatchTaskCommand(BaseModel):
    taskIds: List[str]


class ScheduleUpdate(BaseModel):
    enabled: bool
    cron: str


class MetadataRebuild(BaseModel):
    force: bool = False


class StrmOrphanCleanup(BaseModel):
    paths: List[str]


class StrmGenerate(BaseModel):
    mode: str = "preview"
    subpath: Optional[str] = None


class PackScan(BaseModel):
    url: str


class PackSelection(BaseModel):
    taskId: str
    fileId: str
    fileName: Optional[str] = None


class PackCommit(BaseModel):
    url: str
    selections: List[PackSelection]


class MessagePreview(BaseModel):
    text: str
    subscriptionIds: List[str]


class MessageSelection(BaseModel):
    url: str
    subscriptionId: str
    taskIds: List[str] = []


class MessageCommit(BaseModel):
    # 原文跟着确认一起回来：访问码写在链接旁边的正文里，服务端重新读一遍就
    # 能把它补回链接上，不用为了这件事把码送进浏览器再送回来。
    text: str
    selections: List[MessageSelection]


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.get("/dashboard")
    async def dashboard():
        store = services.pipeline.store
        snapshots = services.pipeline.snapshots
        counts = store.counts()
        runtime = {
            row["drive_id"]: dict(row)
            for row in services.db_conn.execute("SELECT * FROM pan115_runtime_state").fetchall()
        }
        capabilities = {
            row["drive_id"]: dict(row)
            for row in services.db_conn.execute("SELECT * FROM pan115_capability_probe").fetchall()
        }
        drives = []
        for drive in services.db_cloud_repo.fetch_all():
            state = runtime.get(drive["id"], {})
            capability = capabilities.get(drive["id"], {})
            account_state = str(capability.get("account_state") or "")
            capability_valid = {
                "ok": True,
                "invalid": False,
            }.get(account_state)
            drives.append({
                "id": drive["id"], "name": drive["name"], "kind": drive["kind"],
                "credentialConfigured": bool(drive["configs"].get("cookie") or drive["configs"].get("token")),
                "credentialValid": (
                    None if state.get("credential_valid") is None and capability_valid is None
                    else bool(state["credential_valid"]) if state.get("credential_valid") is not None
                    else capability_valid
                ),
                "circuitState": state.get("circuit_state", "closed"), "circuitUntil": state.get("circuit_until"),
                "queueDepth": int(state.get("queue_depth") or 0), "lastRequestAt": state.get("last_request_at"),
                "loginApp": drive["configs"].get("loginApp") or capability.get("login_app") or "web",
                "capabilities": {
                    "account": capability.get("account_state", "unknown"),
                    "files": capability.get("files_state", "unknown"),
                    "folders": capability.get("folders_state", "unknown"),
                    "receiveHistory": capability.get("receive_history_state", "unknown"),
                    "shareReceive": capability.get("share_receive_state", "unknown"),
                },
            })
        trend = store.import_trend()
        # 首页只需要「下一件事什么时候发生」，不需要整张计划表——那张表在
        # 「计划与维护」里，这里给一个时间和一个名字就够了。
        upcoming = services.db_conn.execute(
            """SELECT id, next_run_at FROM automation_schedule
                WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at != ''
                ORDER BY next_run_at LIMIT 1"""
        ).fetchone()
        next_run = (
            {"id": upcoming["id"], "at": upcoming["next_run_at"]} if upcoming else None
        )
        return {
            "connections": {
                "emby": {"configured": bool(services.db_media_repo.fetch_all()), "lastSyncAt": snapshots.latest_emby_sync()},
                "pan115": drives, "pansou": {
                    "configured": bool(services.config.pansouAPIAddress),
                    "healthy": None if not services.pipeline.store.pansou_runtime() else bool(services.pipeline.store.pansou_runtime().get("healthy")),
                    "authEnabled": bool(services.pipeline.store.pansou_runtime().get("auth_enabled")),
                    "channelCount": int(services.pipeline.store.pansou_runtime().get("channel_count") or 0),
                    "pluginCount": int(services.pipeline.store.pansou_runtime().get("plugin_count") or 0),
                    "lastCheckedAt": services.pipeline.store.pansou_runtime().get("last_checked_at"),
                    "errorCode": services.pipeline.store.pansou_runtime().get("error_code"),
                    "resourceRefresh": services.pipeline.resource_refresh_overview(),
                },
                "tmdb": {"configured": bool(services.tmdb_client)},
                "telegram": {
                    **services.telegram_source.account_state(),
                    **services.telegram_source.stats(),
                },
            },
            "stats": {
                "subscriptions": len(services.db_subscription_repo.fetch_all()),
                "libraryItems": len(snapshots.media()),
                "activeTasks": sum(v for k, v in counts.items() if k not in FINISHED_STATE_VALUES),
                "completedTasks": counts.get("completed", 0), "failedTasks": counts.get("failed", 0),
                "importedRecently": trend["recent"], "importedPreviously": trend["previous"],
            },
            "nextRun": next_run,
            "recentImported": to_camel(store.list_tasks("completed", limit=8)),
            "recentFailed": to_camel(store.list_tasks("failed", limit=8)),
            "resources": services.pipeline.resources.stats(),
        }

    @router.get("/discovery/search")
    async def discovery_search(query: str, mediaType: str = "tv"):
        if not services.tmdb_client:
            raise HTTPException(400, "TMDB API Key 未配置")
        if mediaType not in {"movie", "tv"}:
            raise HTTPException(400, "不支持的媒体类型")
        candidates = await (services.tmdb_client.search_movie(query) if mediaType == "movie" else services.tmdb_client.search_tv(query))
        # The id, not just the flag: a result the user already follows should
        # open the subscription they already have, the same way the list opens
        # it, instead of a dead end that only says "已订阅".
        subscribed = {
            int(item["tmdb_id"]): item["id"]
            for item in services.db_subscription_repo.fetch_all()
        }
        result = []
        for candidate in candidates:
            item = candidate.to_dict()
            item.update({
                "mediaType": mediaType, "subscribed": candidate.id in subscribed,
                "subscriptionId": subscribed.get(candidate.id),
                "inLibrary": bool(services.pipeline.snapshots.media_by_tmdb(candidate.id, mediaType)),
                "posterURL": public_poster_url(item.get("posterPath")),
            })
            result.append(item)
        return result

    @router.get("/discovery/{media_type}/{tmdb_id}")
    async def discovery_detail(media_type: str, tmdb_id: int):
        if media_type not in {"movie", "tv"}:
            raise HTTPException(400, "不支持的媒体类型")
        if not services.tmdb_client:
            raise HTTPException(400, "TMDB API Key 未配置")
        detail = await services.tmdb_client.media_details(media_type, tmdb_id)
        detail["posterURL"] = public_poster_url(detail.get("posterPath"))
        tracked = next(
            (item for item in services.db_subscription_repo.fetch_all()
             if int(item["tmdb_id"]) == tmdb_id),
            None,
        )
        detail["subscribed"] = bool(tracked)
        detail["subscriptionId"] = tracked["id"] if tracked else None
        detail["inLibrary"] = bool(services.pipeline.snapshots.media_by_tmdb(tmdb_id, media_type))
        return detail

    @router.get("/library")
    async def library(
        query: Optional[str] = None,
        kind: Optional[str] = None,
        libraryId: Optional[str] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = Query(50, ge=1, le=100),
    ):
        page = services.pipeline.snapshots.media_page(
            query=query,
            kind=kind,
            library_id=libraryId,
            status=status,
            cursor=cursor,
            limit=limit,
        )
        page["items"] = to_camel(page["items"])
        return page

    @router.post("/library/sync")
    async def library_sync(response: Response):
        response.status_code = 202
        return services.jobs.enqueue_emby_sync("manual", force=True)

    @router.get("/library/options")
    async def library_options():
        return to_camel(services.pipeline.snapshots.library_options())

    @router.get("/library/poster/{server_id}/{item_id}")
    async def library_poster(server_id: str, item_id: str):
        server = next((item for item in services.db_media_repo.fetch_all() if item["id"] == server_id), None)
        if not server:
            raise HTTPException(404, "媒体服务器不存在")
        try:
            content, media_type = await services.pipeline.library_sync.client_for(server).image(item_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 500}:
                return Response(status_code=404, headers={"Cache-Control": "private, max-age=300"})
            raise HTTPException(502, "Emby 海报读取失败") from None
        except httpx.HTTPError:
            raise HTTPException(502, "Emby 海报连接失败") from None
        return Response(content, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})

    @router.get("/library/{item_id}")
    async def library_detail(item_id: str):
        item = services.pipeline.snapshots.media_item(item_id)
        if not item:
            raise HTTPException(404, "媒体项目不存在")
        context = _library_context(services, item)
        public_context = {key: value for key, value in context.items() if key not in {"expected", "tasks"}}
        return {
            **to_camel(item),
            **public_context,
            "episodes": _episode_rows(services, item, context),
            "prewarm": _prewarm_for_media(services, item),
        }

    def subscription_poster(subscription: Dict[str, Any]) -> Optional[str]:
        """The TMDB artwork if the row has it, otherwise Emby's own.

        ``poster_path`` is only filled in for subscriptions created from a TMDB
        search; one created from the library page, or before that column
        existed, has nothing.  A list row could carry that gap quietly behind a
        44px thumbnail -- a wall of posters cannot -- so fall back to the image
        Emby already holds for the same TMDB id.  Display only: the column
        still holds TMDB paths and nothing else.
        """
        poster = public_poster_url(subscription.get("poster_path"))
        if poster:
            return poster
        tmdb_id = subscription.get("tmdb_id")
        if not tmdb_id:
            return None
        media = services.pipeline.snapshots.media_by_tmdb(
            int(tmdb_id), subscription.get("kind")
        )
        return public_poster_url((media or {}).get("poster_url"))

    @router.get("/subscriptions")
    async def subscriptions(includeArchived: bool = Query(False)):
        result = []
        for subscription in services.db_subscription_repo.fetch_with_counts(
            includeArchived
        ):
            active_count = int(subscription.pop("active_count"))
            task_count = int(subscription.pop("task_count"))
            expected_count = int(subscription.pop("expected_count"))
            missing_count = int(subscription.pop("missing_count"))
            movie_present = int(subscription.pop("movie_present"))
            if subscription["kind"] == "movie":
                present = movie_present
                missing = 1 - present
            else:
                missing = missing_count
                present = max(0, expected_count - missing)
            item = to_camel(subscription)
            item.update({
                "posterURL": subscription_poster(subscription),
                "status": library_status(
                    subscription["kind"], present, missing,
                    services.pipeline.snapshots.series_status(
                        subscription.get("tmdb_id")
                    ),
                ),
                "taskCount": task_count,
                "activeTaskCount": active_count,
                # 「还缺几集」本来只喂给 status 那个三档结论就丢了。挑订阅的时候
                # 它才是要看的那个数：一部缺 12 集和一部缺 1 集，排在一起是两件
                # 不同紧要的事。
                "missingCount": missing,
            })
            result.append(item)
        return result

    @router.get("/subscriptions/{subscription_id}")
    async def subscription_detail(subscription_id: str):
        subscription = next((item for item in services.db_subscription_repo.fetch_all(True) if item["id"] == subscription_id), None)
        if not subscription:
            raise HTTPException(404, "订阅不存在")
        tasks = services.pipeline.store.list_tasks(subscription_id=subscription_id, limit=500)
        present = services.pipeline.snapshots.present_episodes(int(subscription["tmdb_id"])) if subscription["kind"] == "tv" else set()
        cached = services.pipeline.snapshots.cached_episodes(int(subscription["tmdb_id"])) if subscription["kind"] == "tv" else []
        by_key: Dict[tuple, Dict[str, Any]] = {}
        for episode in cached:
            key = (int(episode["season"]), int(episode["episode"]))
            by_key[key] = {
                "season": key[0], "episode": key[1], "title": episode.get("title"),
                "airDate": episode.get("air_date"), "aired": bool(episode.get("aired")),
                "status": "completed" if key in present else ("not_in_library" if episode.get("aired") else "not_aired"),
                "taskId": None, "pipelineState": None, "function": None,
                "functionLabel": None, "failureStage": None, "retryable": False,
                "canRetry": False, "canCancel": False, "canSelectCandidate": False,
                "canResearch": False, "canConfirmFile": False, "failure": None,
            }
        for task in reversed(tasks):
            if task["state"] in SETTLED_STATE_VALUES or not task.get("season") or not task.get("episode"):
                continue
            key = (int(task["season"]), int(task["episode"]))
            row = by_key.setdefault(key, {
                "season": key[0], "episode": key[1], "title": None,
                "airDate": None, "aired": True, "status": "not_in_library",
                "taskId": None, "pipelineState": None, "function": None,
                "functionLabel": None, "failureStage": None, "retryable": False,
                "canRetry": False, "canCancel": False,
                "canSelectCandidate": False, "canResearch": False,
                "canConfirmFile": False, "failure": None,
            })
            if row["status"] != "completed":
                row.update({"status": task["state"], **_task_episode_fields(services, task)})
        active = [task for task in tasks if task["state"] not in FINISHED_STATE_VALUES]
        return {
            **to_camel(subscription),
            "posterURL": subscription_poster(subscription),
            "tasks": to_camel(tasks),
            "episodes": [by_key[key] for key in sorted(by_key)],
            "activeTaskCount": len(active),
            "prewarm": services.pipeline.resources.prewarm_state(
                services.pipeline._titles(subscription),
                subscription["kind"], int(subscription.get("season") or 0),
            ),
            "resourceRefresh": to_camel(
                services.pipeline.resource_refresh_state(subscription_id)
            ),
        }

    async def create_subscription(payload: SubscriptionCreate) -> Dict[str, Any]:
        _validate_preferences(payload.resolution, payload.quality)
        if any(
            int(item["tmdb_id"]) == payload.tmdbId
            and item["kind"] == payload.kind
            and int(item.get("season") or 0) == int(payload.season or 0)
            for item in services.db_subscription_repo.fetch_all()
        ):
            raise HTTPException(409, "该媒体已在订阅列表中")
        subscription = {
            "id": str(uuid.uuid4()), "title": payload.title, "original_title": payload.originalTitle,
            "tmdb_id": payload.tmdbId, "season": payload.season, "kind": payload.kind,
            "category": payload.category or ("电影" if payload.kind == "movie" else "剧集"),
            "aliases": payload.aliases,
            # The column holds a TMDB path, and the caller hands back whatever
            # it was displaying — which for a library-sourced poster is our own
            # Emby proxy URL.  Storing that points the subscription at the very
            # item whose poster we could not get.
            "poster_path": tmdb_poster_path(payload.posterPath),
            "release_date": payload.releaseDate, "first_air_date": payload.firstAirDate,
            "start_episode": max(1, payload.startEpisode), "enabled": True,
            "resolution": payload.resolution, "quality": payload.quality,
        }
        saved = services.db_subscription_repo.add(subscription)
        subscription["id"] = saved["id"]
        # Classification only reads already collected resources.  It never
        # reaches PanSou/Telegram and lets the first reconcile use catalog-only
        # candidates immediately.
        catalog = ResourceCatalog(services.db_conn)
        catalog.classify_for_subscription(subscription)
        job = services.jobs.enqueue_reconcile(
            subscription["id"], "subscription", sync_emby=False,
            prewarm_after_reconcile=True,
        )
        return {
            **to_camel(subscription),
            "restored": saved["restored"],
            "jobId": job["jobId"],
        }

    @router.post("/subscriptions")
    async def add_subscription(payload: SubscriptionCreate):
        return await create_subscription(payload)

    @router.post("/library/{item_id}/subscribe")
    async def subscribe_library(item_id: str, response: Response):
        media = services.pipeline.snapshots.media_item(item_id)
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

    @router.put("/subscriptions/{subscription_id}")
    async def update_subscription(subscription_id: str, payload: SubscriptionUpdate):
        current = next((item for item in services.db_subscription_repo.fetch_all(True) if item["id"] == subscription_id), None)
        if not current:
            raise HTTPException(404, "订阅不存在")
        values = payload.model_dump(exclude_unset=True)
        mapping = {"startEpisode": "start_episode"}
        _validate_preferences(values.get("resolution"), values.get("quality"))
        with services.db_conn:
            for key, value in values.items():
                column = mapping.get(key, key)
                if column == "enabled": value = int(value)
                services.db_conn.execute(f"UPDATE subscription SET {column} = ? WHERE id = ?", (value, subscription_id))
        return {"status": "ok"}

    @router.delete("/subscriptions/{subscription_id}")
    async def delete_subscription(subscription_id: str):
        current = next(
            (
                item for item in services.db_subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if not current:
            raise HTTPException(404, "订阅不存在")
        services.db_subscription_repo.delete(subscription_id)
        return {"status": "archived"}

    @router.post("/subscriptions/{subscription_id}/restore")
    async def restore_subscription(subscription_id: str):
        try:
            restored = services.db_subscription_repo.restore(subscription_id)
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise HTTPException(409, "已有相同的活跃订阅") from exc
            raise
        if not restored:
            raise HTTPException(404, "归档订阅不存在")
        job = services.jobs.enqueue_reconcile(
            subscription_id, "subscription", sync_emby=False,
            prewarm_after_reconcile=True,
        )
        return {"status": "restored", "jobId": job["jobId"]}

    @router.post("/subscriptions/{subscription_id}/reconcile")
    async def reconcile(subscription_id: str, response: Response):
        item = next((value for value in services.db_subscription_repo.fetch_all() if value["id"] == subscription_id), None)
        if not item:
            raise HTTPException(404, "订阅不存在")
        response.status_code = 202
        return services.jobs.enqueue_reconcile(
            subscription_id, "manual", sync_emby=False
        )

    @router.post("/subscriptions/{subscription_id}/restart")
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
        return services.jobs.enqueue_subscription_restart(subscription_id, "manual")

    @router.post("/subscriptions/{subscription_id}/prewarm")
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
        return services.jobs.enqueue_prewarm(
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

    @router.get("/subscriptions/{subscription_id}/season-aliases")
    async def season_aliases(subscription_id: str):
        """剧集映射：这部剧的编号落到 TMDB 的哪一套坐标上。

        对照和同族名单是同一件事的两半——``source_tmdb_id`` 就是「这条映射由哪个
        TMDB 条目算出来」，界面按条目分组摆，所以一次给全。分成两个请求还有个更实
        际的毛病：探测跑起来时要轮询，两个 query 各自轮询会互相打架。
        """

        item = _subscription_or_404(subscription_id)
        tmdb_id = int(item["tmdb_id"])
        aliases = SeasonAliasStore(services.db_conn).list_for(tmdb_id)
        names = _sibling_names(tmdb_id)
        catalog = ResourceCatalog(services.db_conn)
        siblings = SiblingStore(services.db_conn).list_for(tmdb_id)
        # 本订阅自己的季集结构，从本地集表读，**不打 TMDB**：这是个每次开弹窗都
        # 会走的读接口，为一行说明文字打外网请求不值当。同族那几行摆的是同一个
        # 形状，两边挨着看才看得出差异。
        lengths = catalog.tmdb_season_lengths(tmdb_id)
        return {
            "aliases": [_alias_view(rows, names) for rows in _alias_groups(aliases)],
            "siblings": [_sibling_view(row) for row in siblings],
            "self": {
                "tmdbId": tmdb_id,
                "title": item["title"],
                "seasons": [
                    {"season": season, "episodeCount": lengths[season]}
                    for season in sorted(lengths)
                ],
                "seasonCount": len(lengths) or None,
            },
            # 资源声称、而这部剧现在**翻不动**的发布组季号。它非空就说明库里压着
            # 一批对不上号的资源，等的正是人进来指一个条目——详情页那一行照它亮。
            "pendingSeasons": catalog.pending_publisher_seasons(item),
            "probe": _probe_view(subscription_id),
        }

    @router.post("/subscriptions/{subscription_id}/season-aliases/probe")
    async def probe_season_aliases(subscription_id: str, response: Response):
        _subscription_or_404(subscription_id)
        response.status_code = 202
        return services.jobs.enqueue_season_alias_probe(subscription_id, "manual")

    @router.post("/subscriptions/{subscription_id}/season-aliases/{publisher_season}/apply")
    async def apply_season_alias(subscription_id: str, publisher_season: int):
        """应用即放行：覆盖一改，等资源的任务下一轮调度就选得到源。

        整季一起应用。一个发布组季号可能跨了好几段，只生效半截等于把覆盖写成
        一半——剩下那半截的集号会被当成没有对照，原样落回错的坐标。
        """

        item = _subscription_or_404(subscription_id)
        store = SeasonAliasStore(services.db_conn)
        tmdb_id = int(item["tmdb_id"])
        alias = store.segments_for(tmdb_id, publisher_season)
        if not alias:
            raise HTTPException(404, "季号对照不存在")
        if alias[0]["state"] == "rejected":
            raise HTTPException(409, "这条对照已被标记为错误，请先重新探测")
        updated = store.set_applied(tmdb_id, publisher_season, True)
        ResourceCatalog(services.db_conn).classify_for_subscription(item)
        # 分类改完覆盖，任务却还在等下一轮对账——那批任务等的就是这一下，没有理由
        # 让人再干等一个调度周期。``season`` 传 None：这里的 ``publisher_season``
        # 是**发布组**的季号，和 ``pipeline_task.season``（TMDB 坐标）不是一套编号，
        # 拿它去过滤会一条都唤不醒。WHERE 只认 ``waiting_resource``，那批 failed
        # 的任务一条不动。
        woken = PipelineStore(services.db_conn).wake_waiting_resources(tmdb_id, "tv")
        refreshed = services.pipeline.refresh_awaiting_selection_candidates(item)
        return {
            "alias": _alias_view(updated, _sibling_names(tmdb_id)) if updated else None,
            "wokenTaskCount": woken,
            "refreshedTaskCount": refreshed,
        }

    @router.post("/subscriptions/{subscription_id}/season-aliases/{publisher_season}/reject")
    async def reject_season_alias(subscription_id: str, publisher_season: int):
        item = _subscription_or_404(subscription_id)
        store = SeasonAliasStore(services.db_conn)
        tmdb_id = int(item["tmdb_id"])
        alias = store.segments_for(tmdb_id, publisher_season)
        if not alias:
            raise HTTPException(404, "季号对照不存在")
        was_applied = bool(alias[0]["applied_at"])
        updated = store.reject(tmdb_id, publisher_season)
        if was_applied:
            # 应用过又被推翻，覆盖得跟着退回去。
            ResourceCatalog(services.db_conn).classify_for_subscription(item)
        return {
            "alias": _alias_view(updated, _sibling_names(tmdb_id)) if updated else None
        }

    @router.get("/subscriptions/{subscription_id}/tmdb-siblings")
    async def tmdb_siblings(subscription_id: str):
        """TMDB 上同一部剧的其它条目。名单由探测作业搜出来，状态归人管。"""

        item = _subscription_or_404(subscription_id)
        rows = SiblingStore(services.db_conn).list_for(int(item["tmdb_id"]))
        return {"siblings": [_sibling_view(row) for row in rows]}

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings")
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

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings/{sibling_tmdb_id}/map")
    async def map_from_tmdb_sibling(
        subscription_id: str, sibling_tmdb_id: int, response: Response,
    ):
        """按这个同族条目的编号，算出本订阅的映射。

        和「重新探测」是两条路：探测要在剧集组、绝对编号、几个同族条目之间挑一个，
        所以过 ``decide`` 的三道判据；这里人已经指定了出处，剩下的只是对撞。算完
        仍要人点「应用到资源库」——``state='active'`` 而 ``applied_at`` 是空的。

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
        return services.jobs.enqueue_season_alias_probe(
            subscription_id, "manual", sibling_tmdb_id=sibling_tmdb_id,
        )

    @router.post("/subscriptions/{subscription_id}/tmdb-siblings/{sibling_tmdb_id}")
    async def set_tmdb_sibling_state(
        subscription_id: str, sibling_tmdb_id: int, payload: SiblingState,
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

    @router.post("/subscriptions/{subscription_id}/pack/scan")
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
        if not services.pipeline.manual_pack_gaps(subscription_id):
            raise HTTPException(409, "这部作品当前没有等待资源的集，不需要补集")
        response.status_code = 202
        return services.jobs.enqueue_share_scan(subscription_id, url, "manual")

    @router.post("/message/preview")
    async def preview_message(payload: MessagePreview):
        """读一段消息，说它能补什么。只读，不碰 115，不写任何东西。"""

        try:
            return services.pipeline.preview_message_links(
                payload.text, payload.subscriptionIds,
            )
        except KeyError:
            raise HTTPException(404, "订阅不存在") from None
        except ValueError as exc:
            raise HTTPException(400, redact_sensitive(str(exc))) from None

    @router.post("/message/commit")
    async def commit_message(payload: MessageCommit):
        if not payload.selections:
            raise HTTPException(400, "没有选择任何链接")
        try:
            return services.pipeline.commit_message_links(
                payload.text,
                [selection.model_dump() for selection in payload.selections],
            )
        except TransferAlreadySubmittedError as exc:
            raise HTTPException(409, redact_sensitive(str(exc))) from None
        except KeyError:
            raise HTTPException(404, "订阅或任务不存在") from None
        except ValueError as exc:
            raise HTTPException(400, redact_sensitive(str(exc))) from None

    @router.get("/subscriptions/{subscription_id}/pack/scan")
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

    @router.get("/subscriptions/{subscription_id}/pack/scan/{job_id}")
    async def pack_scan_result(subscription_id: str, job_id: str):
        try:
            return services.job_read_model.pack_scan(job_id, subscription_id)
        except KeyError:
            raise HTTPException(404, "扫描作业不存在") from None

    @router.post("/subscriptions/{subscription_id}/pack/commit")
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
            return services.pipeline.commit_manual_pack(
                subscription_id, payload.url.strip(),
                [selection.model_dump() for selection in payload.selections],
            )
        except TransferAlreadySubmittedError as exc:
            raise HTTPException(409, str(exc))
        except KeyError:
            raise HTTPException(404, "任务不存在")
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @router.post("/library/{item_id}/prewarm")
    async def prewarm_library(item_id: str, response: Response):
        media = services.pipeline.snapshots.media_item(item_id)
        if not media or not media.get("tmdb_id"):
            raise HTTPException(404, "媒体项目不存在或缺少 TMDB ID")
        subscription = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if int(value["tmdb_id"]) == int(media["tmdb_id"])
            ),
            None,
        )
        if not subscription:
            raise HTTPException(409, "仅支持预热已订阅媒体")
        response.status_code = 202
        return services.jobs.enqueue_prewarm(
            subscription["id"], "manual", "manual_library"
        )

    @router.get("/resources/stats")
    async def resource_stats():
        return services.pipeline.resources.stats()

    @router.get("/tasks")
    async def tasks(state: Optional[str] = None, subscriptionId: Optional[str] = None, failureStage: Optional[str] = None, limit: int = 200):
        return to_camel(services.pipeline.store.list_tasks(state, subscriptionId, limit, failureStage))

    @router.get("/tasks/{task_id}")
    async def task_detail(task_id: str):
        try: task = services.pipeline.store.get_task(task_id)
        except KeyError: raise HTTPException(404, "任务不存在")
        return {**to_camel(task), "events": to_camel(services.pipeline.store.events(task_id)), "candidates": to_camel(services.pipeline.store.candidates(task_id))}

    @router.post("/tasks/{task_id}/retry")
    async def retry_task(task_id: str):
        try:
            task = to_camel(services.pipeline.store.retry(task_id))
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError: raise HTTPException(404, "任务不存在")
        except ValueError as exc: raise HTTPException(409, str(exc))

    @router.post("/tasks/batch-retry")
    async def batch_retry(payload: BatchTaskCommand, response: Response):
        response.status_code = 202
        return services.jobs.enqueue_batch_retry(payload.taskIds, "manual")

    @router.post("/system/strm/rebuild")
    async def rebuild_strm(response: Response):
        response.status_code = 202
        return services.jobs.enqueue_strm_rebuild("manual")

    @router.post("/system/strm/generate")
    async def generate_strm(response: Response, payload: Optional[StrmGenerate] = None):
        """Walk the 115 media folder and, in a write mode, act on the diff.

        ``takeover`` claims .strm files another tool wrote, so it stays a
        deliberate request rather than a default: nothing in the UI sends it.
        """
        mode = (payload.mode if payload else "preview") or "preview"
        if mode not in services.jobs.GENERATE_MODES:
            raise HTTPException(status_code=400, detail="不支持的生成模式")
        response.status_code = 202
        return services.jobs.enqueue_strm_generate(
            "manual", mode=mode, subpath=payload.subpath if payload else None,
        )

    @router.get("/system/strm/orphans")
    async def list_strm_orphans():
        return {"items": to_camel(services.db_strm_orphan_repo.fetch_all())}

    @router.post("/system/strm/orphans/delete")
    async def delete_strm_orphans(payload: StrmOrphanCleanup):
        """Delete local .strm files the last full generate reported as orphans.

        Three checks stand between a request and an unlink, and a path has to
        pass all of them: it must be one the most recent scan actually listed,
        it must live under the configured media root, and it must be a .strm.
        Nothing else in the media tree is reachable from here.
        """
        repo = services.db_strm_orphan_repo
        root = Path(str(services.config.localMediaRoot or "").strip()).resolve()
        deleted: List[str] = []
        rejected: List[str] = []
        for raw in payload.paths[:5000]:
            path = Path(str(raw))
            if not repo.contains(str(path)) or path.suffix.lower() != ".strm":
                rejected.append(str(path))
                continue
            try:
                resolved = path.resolve()
                if root not in resolved.parents:
                    rejected.append(str(path))
                    continue
                resolved.unlink(missing_ok=True)
            except OSError:
                rejected.append(str(path))
                continue
            deleted.append(str(path))
        repo.forget(deleted)
        return {"deleted": len(deleted), "rejected": rejected}

    @router.post("/system/metadata/rebuild")
    async def rebuild_metadata(response: Response, payload: Optional[MetadataRebuild] = None):
        response.status_code = 202
        return services.jobs.enqueue_metadata_scrape(
            force=bool(payload and payload.force), source="manual",
        )

    @router.post("/library/{item_id}/scrape")
    async def scrape_media(item_id: str, response: Response):
        media = services.pipeline.snapshots.media_item(item_id)
        if not media:
            raise HTTPException(404, "媒体项目不存在")
        if not media.get("tmdb_id"):
            raise HTTPException(409, "媒体缺少 TMDB ID，无法刮削")
        response.status_code = 202
        # No directory: the sweep finds this item by its folder's {tmdb-id}
        # suffix, which is the only mapping between an Emby item and a path
        # that does not depend on Emby telling us where the file is.
        return services.jobs.enqueue_metadata_scrape(
            tmdb_id=int(media["tmdb_id"]),
            kind=media.get("kind") or "tv",
            emby_item_id=media.get("emby_item_id"),
            force=True,
            source="manual",
        )

    @router.post("/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        try: return to_camel(services.pipeline.store.cancel(task_id))
        except KeyError: raise HTTPException(404, "任务不存在")
        except ValueError as exc: raise HTTPException(409, str(exc))

    @router.get("/tasks/{task_id}/candidates")
    async def candidates(task_id: str):
        return to_camel(services.pipeline.store.candidates(task_id))

    @router.post("/tasks/{task_id}/candidates/refresh")
    async def refresh_candidates(task_id: str):
        try:
            return to_camel(services.pipeline.refresh_task_candidates(task_id))
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/tasks/{task_id}/candidates/check")
    async def check_candidates(task_id: str):
        try:
            services.pipeline.store.get_task(task_id)
        except KeyError:
            raise HTTPException(404, "任务不存在")
        candidates = services.pipeline.store.candidates(task_id, internal=True)[:100]
        if not candidates:
            return {"checked": 0, "candidates": []}
        share_candidates = [item for item in candidates if item.get("transfer_type") == "share"]
        skipped = [item for item in candidates if item.get("transfer_type") in {"ed2k", "magnet"}]
        if not share_candidates:
            return {
                "checked": 0,
                "skipped": len(skipped),
                "skippedTransferTypes": sorted({item.get("transfer_type") for item in skipped}),
                "candidates": to_camel(services.pipeline.store.candidates(task_id)),
            }
        try:
            await services.pipeline._pansou_check(share_candidates)
        except Exception as exc:
            raise HTTPException(502, "盘搜链接检测暂时不可用") from exc
        return {
            "checked": len(share_candidates),
            "skipped": len(skipped),
            "skippedTransferTypes": sorted({item.get("transfer_type") for item in skipped}),
            "candidates": to_camel(services.pipeline.store.candidates(task_id)),
        }

    @router.get("/tasks/{task_id}/transfer-files")
    async def transfer_files(task_id: str):
        """本次转存回来的视频文件，供人指认哪一个是这一集。"""
        try:
            return {"files": services.pipeline.unmatched_transfer_files(task_id)}
        except KeyError:
            raise HTTPException(404, "任务不存在") from None

    @router.post("/tasks/{task_id}/confirm-file")
    async def confirm_transfer_file(task_id: str, payload: ConfirmTransferFile):
        """自动比对拦下之后的唯一放行口：由人指认包里的某个文件。

        文件必须出现在这次转存自己记下的清单里，所以这里放行的只是「选哪一个」，
        改不了「转存收到了什么」。
        """
        try:
            task = to_camel(
                services.pipeline.confirm_transfer_file(task_id, payload.fileId)
            )
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/tasks/{task_id}/select-candidate")
    async def choose_candidate(task_id: str, payload: SelectCandidate):
        try:
            task = to_camel(services.pipeline.store.select_candidate(task_id, payload.candidateId, payload.force))
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError: raise HTTPException(404, "任务或候选资源不存在")
        except ValueError as exc: raise HTTPException(409, str(exc))

    def _operation_or_404(operation_id: str) -> Operation:
        operation = OPERATIONS_BY_ID.get(operation_id)
        if operation is None:
            raise HTTPException(404, "作业不存在")
        return operation

    def _telegram_ready() -> bool:
        try:
            status = services.telegram_source.account_state().get("status")
        except Exception:
            return False
        return services.telegram_source.is_logged_in(status)

    @router.get("/operations")
    async def operations():
        """所有「人能触发一次」的作业，以及各自的定时设置与上次执行。

        「计划与维护」页只读这一条，触发只发 /operations/{id}/run——一个
        动作从此只有一条 API 路径。前置条件在这里判好（Telegram 没登录时
        那三条 available=false），页面据此置灰，而不是让人点了才失败。
        """
        telegram_ready = _telegram_ready()
        items = []
        for item in services.job_read_model.operations():
            available, reason = True, None
            if item["requires"] == "telegram" and not telegram_ready:
                available, reason = False, "Telegram 未登录"
            item = {**item, "available": available, "unavailableReason": reason}
            if item["id"] == "resource.refresh":
                item["detail"] = services.pipeline.resource_refresh_overview()
            items.append(item)
        return {"items": items}

    @router.put("/operations/{operation_id}/schedule")
    async def update_operation_schedule(operation_id: str, payload: ScheduleUpdate):
        operation = _operation_or_404(operation_id)
        if not operation.schedulable:
            raise HTTPException(409, "这个作业不能定时，只能手动触发")
        if not croniter.is_valid(payload.cron):
            raise HTTPException(400, "Cron 表达式无效")
        now = datetime.now().astimezone()
        next_run = croniter(payload.cron, now).get_next(datetime).isoformat()
        with services.db_conn:
            services.db_conn.execute(
                """UPDATE automation_schedule
                      SET enabled = ?, cron = ?, next_run_at = ?, updated_at = ?
                    WHERE id = ?""",
                (int(payload.enabled), payload.cron, next_run,
                 now.isoformat(), operation_id),
            )
        return {"status": "ok", "nextRunAt": next_run}

    @router.post("/operations/{operation_id}/run")
    async def run_operation(operation_id: str, response: Response):
        operation = _operation_or_404(operation_id)
        if operation.requires == "telegram" and not _telegram_ready():
            raise HTTPException(409, "Telegram 未登录，无法执行")
        response.status_code = 202
        result = services.jobs.enqueue_operation(operation_id, "manual")
        if operation.schedulable:
            # 定时计划的 last_run_at 归调度循环用来算下一次；手动跑一次也要
            # 记上，否则刚跑完还会被立刻按计划再排一次。
            now = datetime.now().astimezone().isoformat()
            with services.db_conn:
                services.db_conn.execute(
                    """UPDATE automation_schedule
                          SET last_run_at = ?, updated_at = ? WHERE id = ?""",
                    (now, now, operation_id),
                )
        return result

    return router

from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from app.api_utils import to_camel
from app.domain import (
    FINISHED_STATE_VALUES, library_snapshot_status,
)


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


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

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

    return router

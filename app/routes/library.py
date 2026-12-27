from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response

from app.api_utils import to_camel
from app.contracts.api_console import (
    AsyncJobAccepted,
    LibraryDetailResponse,
    LibraryInventoryPending,
    LibraryOptionItem,
    LibraryPage,
)
from app.contracts.episodes import AirState, schedule_state
from app.services.library_inventory import InventoryUnavailable, _media_cursor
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

    snapshots = services.library()
    tmdb_id = int(tmdb_id)
    present = snapshots.present_episodes(tmdb_id)
    coordinates = snapshots.catalog_coordinates(tmdb_id)
    related = tuple(sorted({source[0] for source in coordinates if source[0]!=tmdb_id}))
    subscriptions = [
        sub for sub in services.db_subscription_repo.fetch_all()
        if sub.get("kind") == "tv"
        and int(sub.get("tmdb_id") or 0) in (tmdb_id,*related)
    ]
    store = services.api_pipeline.store
    tasks = store.tasks_for_media(tmdb_id,related_tmdb_ids=related) if related else store.tasks_for_media(tmdb_id)
    cached = None
    aired_by_tmdb: dict[int,set[tuple[int,int]]] = {}
    if related:
        projected_tasks = []
        for task in tasks:
            position = (task['tmdb_id'],task['season'],task['episode'])
            target = coordinates.get(position,position)
            if target[0] == tmdb_id:
                projected_tasks.append({**task,'tmdb_id':target[0],'season':target[1],'episode':target[2]})
        tasks = projected_tasks
        episodes: dict[tuple[int,int],dict] = {}
        for row in snapshots.catalog_episode_cache((tmdb_id,*related)):
            source = row['tmdb_id'],row['season'],row['episode']
            target = coordinates.get(source,source)
            if target[0] != tmdb_id:
                continue
            if row['aired']:
                aired_by_tmdb.setdefault(source[0],set()).add(source[1:])
            if source[0] == tmdb_id or target[1:] not in episodes:
                episodes[target[1:]] = {**row,'season':target[1],'episode':target[2]}
        cached = list(episodes.values())
    elif subscriptions:
        aired_by_tmdb[tmdb_id] = snapshots.aired_episodes(tmdb_id)
    active = [task for task in tasks if task["state"] not in FINISHED_STATE_VALUES]
    expected: Optional[set[tuple[int, int]]] = None
    if subscriptions:
        expected = set()
        for sub in subscriptions:
            season = sub.get("season")
            start = max(1, int(sub.get("start_episode") or 1))
            namespace = int(sub['tmdb_id'])
            for s,e in aired_by_tmdb.get(namespace,()):
                if (s > 0 if season is None else s == int(season)) and e >= start:
                    target = coordinates.get((namespace,s,e),(namespace,s,e))
                    if target[0] == tmdb_id:
                        expected.add(target[1:])
    missing = set() if expected is None else expected - present
    latest = snapshots.latest_episode(int(tmdb_id))
    # Reading a subscription stays useful during pause/reconciliation, but only an
    # eligible active scope may open the gap list or authorize its actions.
    exact_scopes = [
        (sub, {"subscriptionId": sub["id"], "title": sub["title"], "season": sub.get("season"),
               "startEpisode": max(1, int(sub.get("start_episode") or 1))})
        for sub in subscriptions if int(sub["tmdb_id"]) == tmdb_id and not sub.get("archived_at")
    ]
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
        # A displayed season uses the canonical work's numbering. Do not
        # point it at a differently numbered alias or guess by title.
        "subscriptionScopes": [scope for _, scope in exact_scopes],
        "gapScopes": [scope for sub, scope in exact_scopes if sub.get("enabled") and not sub.get("reconcile_token")],
        "latestEpisodeSeason": latest["season"] if latest else None,
        "latestEpisodeNumber": latest["episode"] if latest else None,
        "latestEpisodeSource": latest["source"] if latest else None,
        "expected": expected,
        "tasks": tasks,
        'cached': cached,
    }


def _episode_rows(services: Any, item: Dict[str, Any], context: Dict[str, Any]) -> List[Dict[str, Any]]:
    tmdb_id = item.get("tmdb_id")
    if item.get("kind") != "tv":
        return []
    present_episodes = services.library().episodes_for_item(item)
    cached = context.get('cached')
    if cached is None:
        cached = services.library().cached_episodes(int(tmdb_id)) if tmdb_id else []
    by_key: Dict[tuple, Dict[str, Any]] = {}
    for episode in cached:
        key = (int(episode["season"]), int(episode["episode"]))
        air = schedule_state(episode.get("air_date"))
        by_key[key] = {
            "season": key[0], "episode": key[1], "title": episode.get("title"),
            "airDate": episode.get("air_date"), "aired": air == AirState.DUE, "airState": air.value,
            "status": {AirState.DUE:"not_in_library", AirState.SCHEDULED:"not_aired",
                       AirState.UNKNOWN:"air_date_unknown"}[air],
            "taskId": None,
        }
    for episode in present_episodes:
        key = (int(episode["season"]), int(episode["episode"]))
        row = by_key.setdefault(key, {
            "season": key[0], "episode": key[1], "title": episode.get("title"),
            "airDate": None, "aired": False, "airState": "unknown", "taskId": None,
        })
        row.update({
            "title": episode.get("title") or row.get("title"),
            "status": "completed",
        })
    for task in reversed(context["tasks"]):
        if task.get("season") is None or task.get("episode") is None:
            continue
        key = (int(task["season"]), int(task["episode"]))
        row = by_key.setdefault(key, {
            "season": key[0], "episode": key[1], "title": None,
            "airDate": None, "aired": False, "airState": "unknown", "status": "air_date_unknown",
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
            and value["kind"] == item["kind"]
        ),
        None,
    )
    if not subscription:
        return {"status": "untracked", "lastCompletedAt": None, "resultCount": 0}
    return services.api_pipeline.resources.prewarm_state(
        services.api_pipeline.titles(subscription), subscription["kind"],
        int(subscription.get("season") or 0),
    )


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/library", response_model=LibraryPage, response_model_exclude_unset=True)
    async def library(
        query: Optional[str] = None,
        kind: Optional[str] = None,
        libraryId: Optional[str] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = Query(50, ge=1, le=100),
    ):
        try:
            _media_cursor(cursor)
        except ValueError:
            raise HTTPException(400, "分页游标无效") from None
        page = await services.library().media_page_async(
            query=query,
            kind=kind,
            library_id=libraryId,
            status=status,
            cursor=cursor,
            limit=limit,
        )
        page["items"] = to_camel(page["items"])
        return page

    @router.post("/library/scan", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def library_scan(response: Response):
        response.status_code = 202
        return services.api_jobs.enqueue_inventory_scan("manual", force=True)

    @router.get("/library/options", response_model=list[LibraryOptionItem], response_model_exclude_unset=True)
    def library_options():
        return to_camel(services.library().library_options())


    @router.get("/library/{item_id}", response_model=LibraryDetailResponse | LibraryInventoryPending, response_model_exclude_unset=True)
    def library_detail(item_id: str):
        library = services.library()
        with library.catalog.snapshot():
            try:
                item = library.media_item(item_id)
                if not item:
                    raise HTTPException(404, "媒体项目不存在")
                context = _library_context(services, item)
                public_context = {key: value for key, value in context.items() if key not in {"expected", "tasks", "cached"}}
                return {
                    **to_camel(item),
                    **public_context,
                    "episodes": _episode_rows(services, item, context),
                    "prewarm": _prewarm_for_media(services, item),
                }
            except InventoryUnavailable as exc:
                if exc.reason not in {"scan_in_progress", "identity_backfill_pending"}:
                    raise
                pending = library.pending_media_display(item_id, exc)
                if pending is None:
                    raise HTTPException(404, "媒体项目不存在") from None
                return pending

    @router.post("/library/{item_id}/prewarm", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def prewarm_library(item_id: str, response: Response):
        media = services.library().media_item(item_id)
        if not media or not media.get("tmdb_id"):
            raise HTTPException(404, "媒体项目不存在或缺少 TMDB ID")
        subscription = next(
            (
                value for value in services.db_subscription_repo.fetch_all()
                if int(value["tmdb_id"]) == int(media["tmdb_id"])
                and value["kind"] == media["kind"]
            ),
            None,
        )
        if not subscription:
            raise HTTPException(409, "仅支持预热已订阅媒体")
        response.status_code = 202
        return services.api_jobs.enqueue_prewarm(
            subscription["id"], "manual", "manual_library"
        )

    @router.post("/library/{item_id}/scrape", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def scrape_media(item_id: str, response: Response):
        media = services.library().media_item(item_id)
        if not media:
            raise HTTPException(404, "媒体项目不存在")
        if not media.get("tmdb_id"):
            raise HTTPException(409, "媒体缺少 TMDB ID，无法刮削")
        response.status_code = 202
        # No directory: the sweep finds this item by its folder's {tmdb-id}
        # suffix, which is the only mapping between an 播放器 item and a path
        # that does not depend on 播放器 telling us where the file is.
        return services.api_jobs.enqueue_metadata_scrape(
            tmdb_id=int(media["tmdb_id"]),
            kind=media.get("kind") or "tv",
            force=True,
            source="manual",
        )

    return router

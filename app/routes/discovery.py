from typing import Any

from fastapi import APIRouter, HTTPException

from app.api_utils import public_poster_url


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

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
            if item["kind"] == mediaType
        }
        result = []
        for candidate in candidates:
            item = candidate.to_dict()
            item.update({
                "mediaType": mediaType, "subscribed": candidate.id in subscribed,
                "subscriptionId": subscribed.get(candidate.id),
                "inLibrary": bool(services.library().media_by_tmdb(candidate.id, mediaType)),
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
             if int(item["tmdb_id"]) == tmdb_id and item["kind"] == media_type),
            None,
        )
        detail["subscribed"] = bool(tracked)
        detail["subscriptionId"] = tracked["id"] if tracked else None
        detail["inLibrary"] = bool(services.library().media_by_tmdb(tmdb_id, media_type))
        return detail

    return router

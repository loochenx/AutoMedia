from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Path

from app.api_utils import public_poster_url
from app.contracts.api_console import DiscoveryDetailResponse, DiscoverySearchItem
from app.services.library_inventory import InventoryUnavailable
from app.services.tmdb import TMDBSearchUnavailable


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/discovery/search", response_model=list[DiscoverySearchItem], response_model_exclude_unset=True)
    async def discovery_search(query: str, mediaType: str = "tv"):
        if not services.tmdb_client:
            raise HTTPException(400, "TMDB API Key 未配置")
        if mediaType not in {"movie", "tv"}:
            raise HTTPException(400, "不支持的媒体类型")
        search = services.tmdb_client.search_movie if mediaType == "movie" else services.tmdb_client.search_tv
        try:
            candidates = await search(query, strict=True)
        except TMDBSearchUnavailable:
            raise HTTPException(502, "TMDB 搜索暂时不可用，请检查连接和 API Key") from None
        # The id, not just the flag: a result the user already follows should
        # open the subscription they already have, the same way the list opens
        # it, instead of a dead end that only says "已订阅".
        subscribed = {
            int(item["tmdb_id"]): item["id"]
            for item in services.db_subscription_repo.fetch_all()
            if item["kind"] == mediaType
        }
        try:
            _, present, _ = services.library().presence_snapshot({(mediaType, candidate.id) for candidate in candidates})
        except InventoryUnavailable:
            present = None
        result = []
        for candidate in candidates:
            item = candidate.to_dict()
            item.update({
                "mediaType": mediaType, "subscribed": candidate.id in subscribed,
                "subscriptionId": subscribed.get(candidate.id),
                "inLibrary": bool(present.get((mediaType, candidate.id))) if present is not None else None,
                "posterURL": public_poster_url(item.get("posterPath")),
            })
            result.append(item)
        return result

    @router.get("/discovery/{media_type}/{tmdb_id}", response_model=DiscoveryDetailResponse, response_model_exclude_unset=True)
    async def discovery_detail(media_type: str, tmdb_id: int = Path(gt=0, le=2**63-1)):
        if media_type not in {"movie", "tv"}:
            raise HTTPException(400, "不支持的媒体类型")
        if not services.tmdb_client:
            raise HTTPException(400, "TMDB API Key 未配置")
        try:
            detail = await services.tmdb_client.media_details(media_type, tmdb_id)
        except httpx.HTTPError:
            raise HTTPException(502, "TMDB 详情暂时不可用") from None
        detail["posterURL"] = public_poster_url(detail.get("posterPath"))
        tracked = [
            item for item in services.db_subscription_repo.fetch_all()
            if int(item["tmdb_id"]) == tmdb_id and item["kind"] == media_type
        ]
        detail["subscribed"] = bool(tracked)
        detail["subscriptionId"] = tracked[0]["id"] if tracked else None
        if media_type == "tv":
            by_season = {item["season"]: item["id"] for item in tracked}
            detail["wholeSeriesSubscriptionId"] = by_season.get(None)
            detail["seasons"] = [
                {**season, "subscriptionId": by_season.get(season["season"])}
                for season in detail.get("seasons", [])
            ]
        try:
            detail["inLibrary"] = bool(services.library().media_by_tmdb(tmdb_id, media_type))
        except InventoryUnavailable:
            detail["inLibrary"] = None
        return detail

    return router

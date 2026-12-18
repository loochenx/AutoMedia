from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Path, Query

from app.api_utils import public_poster_url
from app.contracts.api_console import DiscoveryDetailResponse, DiscoverySearchItem, SubscriptionRangePreview
from app.application.subscription_preview import subscription_range_preview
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
        rows = services.db_subscription_repo.work_scopes(tmdb_id, media_type)
        tracked = [row for row in rows if row["archived_at"] is None]
        detail["subscribed"] = bool(tracked)
        detail["subscriptionId"] = tracked[0]["id"] if len(tracked) == 1 else None
        archived: dict[int | None, str] = {}
        for row in rows:
            if row["archived_at"] is not None:
                archived.setdefault(None if media_type == "movie" else row["season"], row["id"])
        detail["archivedSubscriptionId"] = archived.get(None)
        if media_type == "tv":
            by_season = {item["season"]: item["id"] for item in tracked}
            detail["wholeSeriesSubscriptionId"] = by_season.get(None)
            seasons = {s["season"]: s for s in detail.get("seasons") or ()}
            # Local historical scopes remain addressable when a remote catalog drops a season.
            for row in rows:
                number = row["season"]
                if number is not None:
                    seasons.setdefault(number, {"season": number, "episodeCount": 0})
            detail["seasons"] = [
                {**season, "subscriptionId": by_season.get(number),
                 "archivedSubscriptionId": archived.get(number)}
                for number, season in sorted(seasons.items())
            ]
        try:
            detail["inLibrary"] = bool(services.library().media_by_tmdb(tmdb_id, media_type))
        except InventoryUnavailable:
            detail["inLibrary"] = None
        return detail

    @router.get("/discovery/tv/{tmdb_id}/seasons/{season}/subscription-preview",
                response_model=SubscriptionRangePreview, response_model_exclude_unset=True)
    async def preview_subscription(
        tmdb_id: int = Path(gt=0, le=2**63-1),
        season: int = Path(gt=0, le=2**31-1),
        startEpisode: int = Query(1, ge=1, le=2**53-1),
    ):
        rows = None
        if services.tmdb_client:
            try:
                rows = await services.tmdb_client.season_episodes(tmdb_id, season)
            except (httpx.HTTPError, ValueError, TypeError):
                pass  # A missing schedule is not a season with zero aired episodes.
        try:
            present = services.library().present_episodes(tmdb_id)
        except InventoryUnavailable:
            present = None
        return subscription_range_preview(rows, present, season, startEpisode)

    return router

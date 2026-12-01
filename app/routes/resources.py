from typing import Annotated, Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.api_utils import redacted_http_error
from app.contracts.api_console import (
    AsyncJobAccepted,
    ResourceBindResult,
    ResourceCheckResponse,
    ResourceDetailResponse,
    ResourceMediaOption,
    ResourcePage,
    ResourceStats,
)
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.routes.episode_resources import create_router as episode_resolution_router


class ResourceCheckCommand(BaseModel):
    resourceIds: List[str]
    force: bool = False


class PermanentRecheckCommand(BaseModel):
    resourceIds: List[str]


class ResourceBindMediaCommand(BaseModel):
    tmdbId: int = Field(gt=0, le=2**63-1)
    mediaKind: str
    title: str
    originalTitle: Optional[str] = None
    releaseDate: Optional[str] = None
    firstAirDate: Optional[str] = None
    season: Optional[int] = Field(default=None, ge=0, le=2**63-1)
    episodes: List[Annotated[int, Field(ge=0, le=2**63-1)]] = Field(default_factory=list)
    coverageKind: Optional[str] = None


def _unique_ids(values: List[str], maximum: int) -> List[str]:
    unique = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
    if not unique:
        raise HTTPException(400, "请选择至少一个资源")
    if len(unique) > maximum:
        raise HTTPException(400, f"单次最多选择 {maximum} 个资源")
    return unique


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/resources")
    router.include_router(episode_resolution_router(services))

    @router.get("", response_model=ResourcePage, response_model_exclude_unset=True)
    async def resources(
        query: Optional[str] = None,
        cloudType: Optional[str] = None,
        transferType: Optional[str] = None,
        provider: Optional[str] = None,
        linkState: Optional[str] = None,
        accessCode: Optional[str] = None,
        sourceState: Optional[str] = None,
        sort: str = "latest_published",
        cursor: Optional[str] = None,
        limit: int = Query(default=50, ge=1, le=100),
    ):
        if sort not in {"latest_published", "last_seen", "first_seen", "title"}:
            raise HTTPException(400, "不支持的排序方式")
        if accessCode not in {None, "", "configured", "missing"}:
            raise HTTPException(400, "不支持的访问码筛选")
        if transferType not in {None, "", "share", "ed2k", "magnet"}:
            raise HTTPException(400, "不支持的传输类型")
        if sourceState not in {None, "", "active", "disabled", "stale"}:
            raise HTTPException(400, "不支持的来源状态筛选")
        return await services.api_pipeline.resources.list_resources_async(
            query=query,
            cloud_type=cloudType,
            transfer_type=transferType or None,
            provider=provider,
            link_state=linkState,
            access_code=accessCode,
            source_state=sourceState,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )

    @router.get("/stats", response_model=ResourceStats, response_model_exclude_unset=True)
    async def stats():
        return await services.api_pipeline.resources.stats_async()

    @router.get("/media-options", response_model=list[ResourceMediaOption], response_model_exclude_unset=True)
    def media_options(query: Optional[str] = None):
        return ResourceCatalog(services.db_conn).media_options(query)

    @router.post("/check", response_model=ResourceCheckResponse, response_model_exclude_unset=True)
    async def check_links(payload: ResourceCheckCommand, response: Response):
        resource_ids = _unique_ids(payload.resourceIds, 50)
        rows = services.db_conn.execute(
            f"""SELECT id, transfer_type FROM resource_item
                WHERE id IN ({','.join('?' for _ in resource_ids)})""",
            resource_ids,
        ).fetchall()
        existing = {row["id"] for row in rows}
        if len(existing) != len(resource_ids):
            raise HTTPException(404, "选择中包含不存在的资源")
        skipped = [row["id"] for row in rows if row["transfer_type"] in {"ed2k", "magnet"}]
        skipped_types = sorted({row["transfer_type"] for row in rows if row["transfer_type"] in {"ed2k", "magnet"}})
        share_ids = [row["id"] for row in rows if row["transfer_type"] == "share"]
        if not share_ids:
            response.status_code = 202
            return {
                "jobId": None, "state": "skipped", "deduplicated": False,
                "checked": 0, "skippedResourceIds": skipped,
                "skippedTransferTypes": skipped_types,
            }
        result = services.api_jobs.enqueue_resource_check(
            share_ids, force=payload.force, source="manual"
        )
        response.status_code = 202
        return {
            **result,
            "skippedResourceIds": skipped,
            "skippedTransferTypes": skipped_types,
        }

    @router.post("/recheck-permanent", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def recheck_permanent(payload: PermanentRecheckCommand, response: Response):
        resource_ids = _unique_ids(payload.resourceIds, 20)
        rows = services.db_conn.execute(
            f"""SELECT id, permanent_state, transfer_type FROM resource_item
                WHERE id IN ({','.join('?' for _ in resource_ids)})""",
            resource_ids,
        ).fetchall()
        if len(rows) != len(resource_ids):
            raise HTTPException(404, "选择中包含不存在的资源")
        if any(row["transfer_type"] in {"ed2k", "magnet"} for row in rows):
            raise HTTPException(409, "离线资源无需链接复核")
        if any(not row["permanent_state"] for row in rows):
            raise HTTPException(409, "只能重新检测当前永久失效的资源")
        response.status_code = 202
        return services.api_jobs.enqueue_permanent_recheck(
            resource_ids, source="manual"
        )

    @router.get("/{resource_id}", response_model=ResourceDetailResponse, response_model_exclude_unset=True)
    def detail(resource_id: str):
        try:
            return services.api_pipeline.resources.resource_detail(resource_id)
        except KeyError:
            raise HTTPException(404, "资源不存在") from None

    @router.post("/{resource_id}/bind-media", response_model=ResourceBindResult, response_model_exclude_unset=True)
    async def bind_media(resource_id: str, payload: ResourceBindMediaCommand):
        if payload.mediaKind not in {"movie", "tv"}:
            raise HTTPException(400, "媒体类型仅支持 movie 或 tv")
        if not payload.title.strip():
            raise HTTPException(400, "媒体标题不能为空")
        if len(payload.episodes) > 300 or any(int(value) <= 0 for value in payload.episodes):
            raise HTTPException(400, "集数范围无效")
        catalog = ResourceCatalog(services.db_conn)
        try:
            result = catalog.bind_resource_to_media(
                resource_id, tmdb_id=payload.tmdbId, media_kind=payload.mediaKind,
                title=payload.title.strip(), original_title=payload.originalTitle,
                release_date=payload.releaseDate, first_air_date=payload.firstAirDate,
                season=payload.season, episodes=payload.episodes,
                coverage_kind=payload.coverageKind,
            )
        except KeyError:
            raise HTTPException(404, "资源不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None
        wake = PipelineStore(services.db_conn).wake_waiting_resources(
            payload.tmdbId, payload.mediaKind, payload.season
        )
        refreshed = 0
        for subscription in services.db_subscription_repo.fetch_all():
            if (
                int(subscription.get("tmdb_id") or 0) == payload.tmdbId
                and subscription.get("kind") == payload.mediaKind
            ):
                refreshed += services.api_pipeline.refresh_awaiting_selection_candidates(
                    subscription,
                    season=payload.season,
                )
        return {
            **result,
            "wokenTaskCount": wake,
            "refreshedTaskCount": refreshed,
        }

    @router.post(
        "/{resource_id}/origins/{origin_id}/reveal-access",
        include_in_schema=False,
    )
    async def retired_reveal_access(resource_id: str, origin_id: str):
        del resource_id, origin_id
        raise HTTPException(404, "访问码读取接口已移除")

    return router

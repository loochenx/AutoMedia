from hashlib import sha256
import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.contracts.api_responses import EpisodeWork
from app.api_utils import redacted_http_error
from app.services.episode_gap_query import GapFilter, GapGroup, gap_page, verified_gap_ids
from app.services.episode_gaps import searchable_tasks
from app.services.gap_activity import search_request
from app.services.gap_insights import numbering_audit
from app.services.library_inventory import InventoryUnavailable


class GapSearch(BaseModel):
    source: str
    query: str
    scope: str
    checkedAt: str
    hits: int
    status: str


class GapAlternative(BaseModel):
    source: str
    kind: str
    resolution: str | None


class SourceOutcome(BaseModel):
    source: str
    name: str | None
    indexed: int
    delivered: int


class GapItem(BaseModel):
    subscriptionId: str
    title: str
    season: int
    episode: int
    taskId: str | None
    group: GapGroup
    reason: str
    firstSeenAt: str | None
    nextSearchAt: str | None
    canSearch: bool
    searches: list[GapSearch]
    alternatives: list[GapAlternative] | None = None
    episodeWork: EpisodeWork | None = None
    watchReason: str | None = None
    requiresDecision: bool = False
    decisionLabel: str | None = None


class GapScope(BaseModel):
    subscriptionId: str
    season: int | None = None
    episode: int | None = None


class GapPage(BaseModel):
    total: int
    counts: dict[str, int]
    inventoryBlocked: int
    searchable: int
    items: list[GapItem]
    outcomes: list[SourceOutcome]
    scope: GapScope | None = None


class NumberingReview(BaseModel):
    taskId: str
    title: str
    declaredSeason: int
    outputSeason: int
    episode: int


class NumberingAudit(BaseModel):
    total: int
    items: list[NumberingReview]


class GapRefresh(BaseModel):
    taskIds: list[str] | None = Field(default=None, min_length=1, max_length=500)
    deep: bool = False
    requestId: UUID | None = None


class GapJob(BaseModel):
    jobId: str
    acceptedCount: int


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/subscriptions/gaps")

    @router.get("", response_model=GapPage)
    async def list_gaps(
        limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0), filter: GapFilter = "all",
        subscriptionId: str | None = Query(default=None, min_length=1, max_length=128),
        season: int | None = Query(default=None, ge=0, le=9999),
        episode: int | None = Query(default=None, ge=1, le=99999),
    ):
        if (season is not None and subscriptionId is None) or (episode is not None and season is None):
            raise HTTPException(422, "请指定缺集所属订阅和季")
        result = gap_page(services.db_conn.connection(), services.library(), limit=limit, offset=offset, group=filter,
                          pipeline=services.api_pipeline, subscription_id=subscriptionId,
                          season_filter=season, episode_filter=episode)
        if subscriptionId is not None:
            result["scope"] = GapScope(subscriptionId=subscriptionId, season=season, episode=episode)
        return result

    @router.get("/numbering-audit", response_model=NumberingAudit)
    async def audit_numbering(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0)):
        return numbering_audit(services.db_conn.connection(), limit=limit, offset=offset)

    @router.get("/refresh/{request_id}", response_model=GapJob)
    async def get_gap_request(request_id: UUID):
        receipt = search_request(services.db_conn.connection(), str(request_id))
        if not receipt:
            raise HTTPException(404, "尚未确认补搜接单")
        return GapJob(jobId=receipt["jobId"], acceptedCount=receipt["acceptedCount"])

    @router.post("/refresh", response_model=GapJob)
    async def refresh_gaps(payload: GapRefresh):
        conn = services.db_conn.connection()
        request = None
        if payload.requestId:
            fingerprint = sha256(json.dumps([sorted(set(payload.taskIds or [])), payload.deep]).encode()).hexdigest()
            request = (str(payload.requestId), fingerprint)
            if receipt := search_request(conn, request[0]):
                if receipt["fingerprint"] != fingerprint:
                    raise HTTPException(409, "此补搜请求已绑定到其他分集")
                return GapJob(jobId=receipt["jobId"], acceptedCount=receipt["acceptedCount"])
        try:
            ids = verified_gap_ids(conn, services.library(), searchable_tasks(conn, payload.taskIds or None))
        except InventoryUnavailable:
            raise HTTPException(409, "库存尚未核实，请在库存核对完成后重试") from None
        if not ids:
            raise HTTPException(409, "暂无可补搜的缺集，请刷新库存和任务状态")
        try:
            job_id = services.api_jobs.enqueue_gap_search(sorted(ids), payload.deep, request=request)
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None
        if request and (receipt := search_request(conn, request[0])):
            return GapJob(jobId=receipt["jobId"], acceptedCount=receipt["acceptedCount"])
        return GapJob(jobId=job_id, acceptedCount=len(ids))

    return router

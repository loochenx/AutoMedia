from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services.episode_gap_query import GapFilter, GapGroup, gap_page, verified_gap_ids
from app.services.episode_gaps import searchable_tasks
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


class GapPage(BaseModel):
    total: int
    counts: dict[str, int]
    inventoryBlocked: int
    searchable: int
    items: list[GapItem]
    outcomes: list[SourceOutcome]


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
    taskIds: list[str] = Field(default_factory=list, max_length=500)
    deep: bool = False


class GapJob(BaseModel):
    jobId: str


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/subscriptions/gaps")

    @router.get("", response_model=GapPage)
    async def list_gaps(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0), filter: GapFilter = "all"):
        return gap_page(services.db_conn.connection(), services.library(), limit=limit, offset=offset, group=filter,
                        pipeline=services.api_pipeline)

    @router.get("/numbering-audit", response_model=NumberingAudit)
    async def audit_numbering(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0)):
        return numbering_audit(services.db_conn.connection(), limit=limit, offset=offset)

    @router.post("/refresh", response_model=GapJob)
    async def refresh_gaps(payload: GapRefresh):
        conn = services.db_conn.connection()
        try:
            ids = verified_gap_ids(conn, services.library(), searchable_tasks(conn, payload.taskIds or None))
        except InventoryUnavailable:
            raise HTTPException(409, "库存尚未核实，请在库存核对完成后重试") from None
        if not ids:
            raise HTTPException(409, "暂无可补搜的缺集，请刷新库存和任务状态")
        return GapJob(jobId=services.api_jobs.enqueue_gap_search(sorted(ids), payload.deep))

    return router

from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel


class ResourceCheckCommand(BaseModel):
    resourceIds: List[str]
    force: bool = False


class PermanentRecheckCommand(BaseModel):
    resourceIds: List[str]


def _unique_ids(values: List[str], maximum: int) -> List[str]:
    unique = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
    if not unique:
        raise HTTPException(400, "请选择至少一个资源")
    if len(unique) > maximum:
        raise HTTPException(400, f"单次最多选择 {maximum} 个资源")
    return unique


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/resources")

    @router.get("")
    async def resources(
        query: Optional[str] = None,
        cloudType: Optional[str] = None,
        provider: Optional[str] = None,
        linkState: Optional[str] = None,
        accessCode: Optional[str] = None,
        sourceState: Optional[str] = None,
        sort: str = "last_seen",
        cursor: Optional[str] = None,
        limit: int = Query(default=50, ge=1, le=100),
    ):
        if sort not in {"last_seen", "first_seen", "title"}:
            raise HTTPException(400, "不支持的排序方式")
        if accessCode not in {None, "", "configured", "missing"}:
            raise HTTPException(400, "不支持的访问码筛选")
        if sourceState not in {None, "", "active", "disabled", "stale"}:
            raise HTTPException(400, "不支持的来源状态筛选")
        return services.pipeline.resources.list_resources(
            query=query,
            cloud_type=cloudType,
            provider=provider,
            link_state=linkState,
            access_code=accessCode,
            source_state=sourceState,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )

    @router.get("/stats")
    async def stats():
        return services.pipeline.resources.stats()

    @router.post("/check")
    async def check_links(payload: ResourceCheckCommand, response: Response):
        resource_ids = _unique_ids(payload.resourceIds, 50)
        existing = {
            row["id"]
            for row in services.db_conn.execute(
                f"""SELECT id FROM resource_item
                    WHERE id IN ({','.join('?' for _ in resource_ids)})""",
                resource_ids,
            ).fetchall()
        }
        if len(existing) != len(resource_ids):
            raise HTTPException(404, "选择中包含不存在的资源")
        response.status_code = 202
        return services.jobs.enqueue_resource_check(
            resource_ids, force=payload.force, source="manual"
        )

    @router.post("/recheck-permanent")
    async def recheck_permanent(payload: PermanentRecheckCommand, response: Response):
        resource_ids = _unique_ids(payload.resourceIds, 20)
        rows = services.db_conn.execute(
            f"""SELECT id, permanent_state FROM resource_item
                WHERE id IN ({','.join('?' for _ in resource_ids)})""",
            resource_ids,
        ).fetchall()
        if len(rows) != len(resource_ids):
            raise HTTPException(404, "选择中包含不存在的资源")
        if any(not row["permanent_state"] for row in rows):
            raise HTTPException(409, "只能重新检测当前永久失效的资源")
        response.status_code = 202
        return services.jobs.enqueue_permanent_recheck(
            resource_ids, source="manual"
        )

    @router.get("/{resource_id}")
    async def detail(resource_id: str):
        try:
            return services.pipeline.resources.resource_detail(resource_id)
        except KeyError:
            raise HTTPException(404, "资源不存在") from None

    @router.post("/{resource_id}/origins/{origin_id}/reveal-access")
    async def reveal_access(resource_id: str, origin_id: str, response: Response):
        try:
            result = services.pipeline.resources.reveal_origin_access(resource_id, origin_id)
        except KeyError:
            raise HTTPException(404, "资源来源不存在") from None
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return result

    return router

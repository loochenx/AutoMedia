from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Query


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/jobs")

    @router.get("/summary")
    async def summary():
        return services.job_read_model.summary()

    @router.get("")
    async def jobs(
        module: Optional[str] = None,
        function: Optional[str] = None,
        state: Optional[str] = None,
        source: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = Query(100, ge=1, le=200),
    ):
        if module and module not in {"media", "resources", "sync", "system"}:
            raise HTTPException(400, "任务模块无效")
        if function and function not in {
            "search", "transfer", "organize", "strm", "emby", "sync", "system",
        }:
            raise HTTPException(400, "任务功能无效")
        if state and state not in {
            "queued", "running", "waiting_user", "waiting_resource",
            "waiting_retry", "succeeded", "failed", "cancelled",
        }:
            raise HTTPException(400, "任务状态无效")
        return services.job_read_model.list(
            module=module, function=function, state=state, source=source,
            cursor=cursor, limit=limit,
        )

    @router.post("/clear-completed")
    async def clear_completed():
        return services.job_read_model.clear_completed()

    @router.post("/clear-failed")
    async def clear_failed():
        return services.job_read_model.clear_failed()

    @router.get("/track")
    async def track(ids: Optional[List[str]] = Query(default=None)):
        try:
            return services.job_read_model.track(ids or [])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.get("/{job_id}")
    async def detail(job_id: str):
        try:
            return services.job_read_model.detail(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None

    @router.post("/{job_id}/retry")
    async def retry(job_id: str):
        try:
            return services.job_read_model.retry(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/{job_id}/cancel")
    async def cancel(job_id: str):
        try:
            return services.job_read_model.cancel(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    return router

from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response

from app.api_utils import redacted_http_error
from app.contracts.api_responses import ClearFailedResponse, EpisodeTransferFacts, JobDetail, JobPage, JobSummaryResponse, JobTrack
from app.contracts.diagnostics import DiagnosticReport
from app.application.transfer_evidence import episode_facts
from app.application import transfer_observations
from app.contracts.api_responses import TransferObservationRequest, TransferObservationView
from app.file_work import read_snapshot
from app.job_center.diagnostics import job_diagnostics
from app.job_center.page_query import JobAttention, JobDisposition, JobPageFilters, job_page_json


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/jobs")

    @router.get("/summary", response_model=JobSummaryResponse, response_model_exclude_unset=True)
    async def summary():
        return {**services.job_read_model.summary(), "decisionInbox": True, "decisionDeepLinks": True}

    @router.get("", response_model=JobPage, response_model_exclude_unset=True)
    async def jobs(
        module: Optional[str] = None,
        function: Optional[str] = None,
        state: Optional[str] = None,
        states: Optional[str] = None,
        source: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = Query(100, ge=1, le=200),
        attention: JobAttention | None = None,
        disposition: JobDisposition | None = None,
    ):
        if module and module not in {"media", "resources", "sync", "system"}:
            raise HTTPException(400, "任务模块无效")
        if function and function not in {
            "search", "transfer", "organize", "strm", "delivery", "sync", "system",
        }:
            raise HTTPException(400, "任务功能无效")
        # 界面按「需要处理 / 进行中 / 等待中 / 已完成」分段，一段对应两三个状态。
        # 让客户端为一段发三次请求只会把分页搅乱，所以这里收逗号分隔的一组。
        selected = [item for item in (states or "").split(",") if item]
        if state:
            selected.append(state)
        invalid = set(selected) - {
            "queued", "running", "waiting_user", "waiting_resource",
            "waiting_retry", "succeeded", "failed", "cancelled",
        }
        if invalid:
            raise HTTPException(400, "任务状态无效")
        body = await job_page_json(services.db_conn.connection(), JobPageFilters(
            module=module, function=function, source=source,
            cursor=cursor, limit=limit, states=tuple(selected), attention=attention, disposition=disposition,
            automatic_search=services.config.resourcePrewarmScope != "disabled",
        ))
        return Response(content=body, media_type="application/json")

    @router.post("/clear-completed")
    async def clear_completed():
        return services.job_commands.clear_completed()

    @router.post("/clear-failed", response_model=ClearFailedResponse)
    async def clear_failed():
        return services.job_commands.clear_failed()

    @router.get("/track", response_model=JobTrack, response_model_exclude_unset=True)
    async def track(ids: Optional[List[str]] = Query(default=None)):
        try:
            return services.job_read_model.track(ids or [])
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.get("/{job_id}", response_model=JobDetail, response_model_exclude_unset=True)
    async def detail(job_id: str):
        try:
            return services.job_read_model.detail(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None

    @router.get("/{job_id}/transfer-facts", response_model=EpisodeTransferFacts)
    async def transfer_facts(job_id: str, response: Response):
        if not job_id.startswith("media:"):
            raise HTTPException(404, "媒体任务不存在")
        config = services.config
        policy = getattr(config, "inventory", None) or {}
        response.headers["Cache-Control"] = "no-store"
        try:
            return await read_snapshot(services.db_conn.connection(), lambda conn: episode_facts(
                conn, job_id[6:], root_id=policy.get("rootId"), binding_version=policy.get("bindingVersion"),
                local_path=config.localMediaRoot,
            ))
        except KeyError:
            raise HTTPException(404, "媒体任务不存在") from None

    @router.get("/{job_id}/transfer-observations", response_model=TransferObservationView)
    async def observations(job_id: str, response: Response):
        if not job_id.startswith("media:"):
            raise HTTPException(404, "媒体任务不存在")
        response.headers["Cache-Control"]="no-store"
        try:
            return await read_snapshot(services.db_conn.connection(),lambda conn:transfer_observations.view(conn,job_id[6:]))
        except KeyError:
            raise HTTPException(404, "媒体任务不存在") from None

    @router.post("/{job_id}/transfer-observations", response_model=TransferObservationView)
    async def observe_transfer(job_id: str, body: TransferObservationRequest, response: Response):
        if not job_id.startswith("media:"):
            raise HTTPException(404, "媒体任务不存在")
        response.headers["Cache-Control"]="no-store"
        try:
            return await transfer_observations.check(services.db_conn.connection(),job_id[6:],body.scopeKey,
                body.operationId,services.api_pipeline.observation_drive)
        except transfer_observations.ScopeChanged:
            raise HTTPException(409,"原请求无法核对，请刷新本地记录") from None
        except KeyError:
            raise HTTPException(404, "媒体任务不存在") from None

    @router.get("/{job_id}/diagnostics", response_model=DiagnosticReport)
    async def diagnostics(job_id: str, response: Response, download: bool = False):
        try:
            job = services.job_read_model.detail(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None
        if download:
            response.headers["Content-Disposition"] = 'attachment; filename="automedia-job-diagnostics.json"'
        response.headers["Cache-Control"] = "no-store"
        return job_diagnostics(services.db_conn.connection(), job)

    @router.post("/{job_id}/retry")
    async def retry(job_id: str):
        try:
            return services.job_commands.retry(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.post("/{job_id}/cancel")
    async def cancel(job_id: str):
        try:
            return services.job_commands.cancel(job_id)
        except KeyError:
            raise HTTPException(404, "作业不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    return router

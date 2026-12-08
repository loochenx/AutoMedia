"""Administrator update controls; execution continues outside the web process."""

import asyncio
from collections.abc import Sequence
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Response

from app.contracts.diagnostics import DiagnosticReport
from app.contracts.system_updates import (
    INSTALL_PLAN_CHANGED, SUITE_UPDATE_SERVICES, ReleaseChannel, SystemUpdateView, UpdateAccepted, UpdateOperation, UpdatePolicy, UpdateRequestReceipt, UpdateSelection,
    UpdateServiceID,
)
from app.services.system_updates import SystemUpdates, UpdateConflict, UpdatePlanChanged, UpdateUnavailable


class UpdateServices(Protocol):
    system_updates: SystemUpdates


def create_router(services: UpdateServices) -> APIRouter:
    router = APIRouter()

    @router.get("/system/updates", response_model=SystemUpdateView,
                response_model_exclude_unset=True)
    async def status():
        return await asyncio.to_thread(services.system_updates.status)

    async def submit(operation: UpdateOperation, selected: Sequence[UpdateServiceID] | None = None,
                     *, automatic: bool | None = None, channel: ReleaseChannel | None = None, request_id: UUID | None = None,
                     plan_token: str | None = None, check_first: bool = False):
        try:
            if check_first:
                return await asyncio.to_thread(services.system_updates.submit, operation, selected,
                                               check_first=True, request_id=request_id)
            if plan_token is not None:
                return await asyncio.to_thread(services.system_updates.submit, operation, selected,
                                               plan_token=plan_token, request_id=request_id)
            if channel is not None:
                return await asyncio.to_thread(services.system_updates.submit, operation, selected,
                                               automatic=automatic, channel=channel, request_id=request_id)
            if request_id is None:
                return await asyncio.to_thread(services.system_updates.submit, operation, selected, automatic=automatic)
            return await asyncio.to_thread(services.system_updates.submit, operation, selected,
                                           automatic=automatic, request_id=request_id)
        except UpdatePlanChanged as exc:
            raise HTTPException(409, detail=INSTALL_PLAN_CHANGED) from exc
        except UpdateConflict as exc:
            raise HTTPException(409, detail="更新已排队或执行中") from exc
        except (UpdateUnavailable, OSError, ValueError) as exc:
            raise HTTPException(503, detail="更新服务或更新源不可用") from exc

    @router.post("/system/updates/check", status_code=202, response_model=UpdateAccepted,
                 response_model_exclude_unset=True)
    async def check(request_id: Annotated[UUID | None, Header(alias="X-Update-Request-ID")] = None):
        return await submit("check", request_id=request_id)

    @router.post("/system/updates/run", status_code=202, response_model=UpdateAccepted,
                 response_model_exclude_unset=True)
    async def update(payload: UpdateSelection, request_id: Annotated[UUID | None, Header(alias="X-Update-Request-ID")] = None):
        return await submit("update", payload.services, request_id=request_id, plan_token=payload.planToken,
                            check_first=payload.checkFirst)

    @router.put("/system/updates/policy", status_code=202, response_model=UpdateAccepted,
                response_model_exclude_unset=True)
    async def policy(payload: UpdatePolicy, request_id: Annotated[UUID | None, Header(alias="X-Update-Request-ID")] = None):
        selected = sorted(SUITE_UPDATE_SERVICES) if payload.target == "suite" else None
        return await submit("policy", selected, automatic=payload.automatic, channel=payload.channel, request_id=request_id)

    @router.post("/system/updates/requests/{request_id}/cancel", status_code=202, response_model=UpdateAccepted)
    async def cancel(request_id: UUID):
        try:
            return await asyncio.to_thread(services.system_updates.cancel, request_id)
        except UpdateConflict as exc:
            raise HTTPException(409, detail="当前更新无法取消") from exc
        except (UpdateUnavailable, OSError) as exc:
            raise HTTPException(503, detail="更新执行器暂不可用") from exc

    @router.post("/system/updates/requests/{request_id}/resolve", response_model=UpdateRequestReceipt,
                response_model_exclude_unset=True)
    async def request_status(request_id: UUID):
        try:
            return await asyncio.to_thread(services.system_updates.request_status, request_id)
        except (OSError, ValueError) as exc:
            raise HTTPException(503, detail="请求状态暂不可用") from exc

    @router.get("/system/updates/requests/{request_id}/diagnostics", response_model=DiagnosticReport)
    async def diagnostics(request_id: UUID, response: Response, download: bool = False):
        report = await asyncio.to_thread(services.system_updates.diagnostics, request_id)
        if report is None:
            raise HTTPException(404, detail="未找到该更新请求的诊断记录")
        if download:
            response.headers["Content-Disposition"] = 'attachment; filename="automedia-update-diagnostics.json"'
        response.headers["Cache-Control"] = "no-store"
        return report

    return router

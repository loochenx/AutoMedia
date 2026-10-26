"""Administrator update controls; execution continues outside the web process."""

import asyncio
from typing import Protocol

from fastapi import APIRouter, HTTPException

from app.contracts.system_updates import (
    SystemUpdateStatus, UpdateAccepted, UpdateOperation, UpdatePolicy, UpdateSelection,
    UpdateServiceID,
)
from app.services.system_updates import SystemUpdates, UpdateConflict, UpdateUnavailable


class UpdateServices(Protocol):
    system_updates: SystemUpdates


def create_router(services: UpdateServices) -> APIRouter:
    router = APIRouter()

    @router.get("/system/updates", response_model=SystemUpdateStatus,
                response_model_exclude_unset=True)
    async def status():
        return await asyncio.to_thread(services.system_updates.status)

    async def submit(operation: UpdateOperation, selected: list[UpdateServiceID] | None = None,
                     *, automatic: bool | None = None):
        try:
            return await asyncio.to_thread(
                services.system_updates.submit, operation, selected, automatic=automatic,
            )
        except UpdateConflict as exc:
            raise HTTPException(409, detail="已有更新正在执行或排队") from exc
        except (UpdateUnavailable, OSError) as exc:
            raise HTTPException(503, detail="更新执行器不可用或更新源尚未配置") from exc

    @router.post("/system/updates/check", status_code=202, response_model=UpdateAccepted,
                 response_model_exclude_unset=True)
    async def check():
        return await submit("check")

    @router.post("/system/updates/run", status_code=202, response_model=UpdateAccepted,
                 response_model_exclude_unset=True)
    async def update(payload: UpdateSelection):
        return await submit("update", payload.services)

    @router.put("/system/updates/policy", status_code=202, response_model=UpdateAccepted,
                response_model_exclude_unset=True)
    async def policy(payload: UpdatePolicy):
        return await submit("policy", automatic=payload.automatic)

    return router

from datetime import datetime
from typing import Any

from croniter import croniter
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.contracts.api_console import (
    AsyncJobAccepted,
    OperationListResponse,
    ScheduleUpdateResult,
)
from app.job_center.operations import OPERATIONS_BY_ID, Operation


class ScheduleUpdate(BaseModel):
    enabled: bool
    cron: str


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    def _operation_or_404(operation_id: str) -> Operation:
        operation = OPERATIONS_BY_ID.get(operation_id)
        if operation is None:
            raise HTTPException(404, "作业不存在")
        return operation

    def _telegram_ready() -> bool:
        try:
            status = services.telegram_source.account_state().get("status")
        except Exception:
            return False
        return services.telegram_source.is_logged_in(status)

    @router.get("/operations", response_model=OperationListResponse, response_model_exclude_unset=True)
    async def operations():
        """所有「人能触发一次」的作业，以及各自的定时设置与上次执行。

        「计划与维护」页只读这一条，触发只发 /operations/{id}/run——一个
        动作从此只有一条 API 路径。前置条件在这里判好（Telegram 没登录时
        那三条 available=false），页面据此置灰，而不是让人点了才失败。
        """
        telegram_ready = _telegram_ready()
        items = []
        for item in services.job_read_model.operations():
            available, reason = True, None
            if item["requires"] == "telegram" and not telegram_ready:
                available, reason = False, "Telegram 未登录"
            item = {**item, "available": available, "unavailableReason": reason}
            if item["id"] == "resource.refresh":
                item["detail"] = services.api_pipeline.resource_refresh_overview()
            items.append(item)
        return {"items": items}

    @router.put("/operations/{operation_id}/schedule", response_model=ScheduleUpdateResult, response_model_exclude_unset=True)
    async def update_operation_schedule(operation_id: str, payload: ScheduleUpdate):
        operation = _operation_or_404(operation_id)
        if not operation.schedulable:
            raise HTTPException(409, "这个作业不能定时，只能手动触发")
        if not croniter.is_valid(payload.cron):
            raise HTTPException(400, "Cron 表达式无效")
        now = datetime.now().astimezone()
        next_run = croniter(payload.cron, now).get_next(datetime).isoformat()
        with services.db_conn:
            services.db_conn.execute(
                """UPDATE automation_schedule
                      SET enabled = ?, cron = ?, next_run_at = ?, updated_at = ?
                    WHERE id = ?""",
                (int(payload.enabled), payload.cron, next_run,
                 now.isoformat(), operation_id),
            )
        return {"status": "ok", "nextRunAt": next_run}

    @router.post("/operations/{operation_id}/run", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def run_operation(operation_id: str, response: Response):
        operation = _operation_or_404(operation_id)
        if operation.requires == "telegram" and not _telegram_ready():
            raise HTTPException(409, "Telegram 未登录，无法执行")
        response.status_code = 202
        result = services.api_jobs.enqueue_operation(operation_id, "manual")
        if operation.schedulable:
            # 定时计划的 last_run_at 归调度循环用来算下一次；手动跑一次也要
            # 记上，否则刚跑完还会被立刻按计划再排一次。
            now = datetime.now().astimezone().isoformat()
            with services.db_conn:
                services.db_conn.execute(
                    """UPDATE automation_schedule
                          SET last_run_at = ?, updated_at = ? WHERE id = ?""",
                    (now, now, operation_id),
                )
        return result

    return router

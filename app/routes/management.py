from collections.abc import Callable
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response

from app.contracts.management import (
    LoginPayload, LoginResult, LogPage, LogoutResult, SessionStatus, SystemStatus, SystemVersion,
)
from app.log_buffer import log_buffer_handler
from app.security import SecurityManager
from app.version import active_version


def _log_moment(value: Optional[str]) -> Optional[datetime]:
    """时间窗的端点可能来自作业记录（UTC），日志自己记的是本地时区。两边的
    字符串直接比大小会差整整八小时，所以一律解析成带时区的时刻再比。"""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def create_router(security: SecurityManager, process_status: Callable[[], dict]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.post("/auth/login", response_model=LoginResult)
    async def login(payload: LoginPayload, request: Request, response: Response):
        client = security.client_key(request)
        security.rate_limiter.check(client)
        if not security.verify_credentials(payload.username, payload.password):
            security.rate_limiter.record_failure(client)
            raise HTTPException(401, "用户名或密码错误")
        security.rate_limiter.reset(client)
        token, csrf = security.create_session()
        security.set_session_cookie(response, token)
        return {"authenticated": True, "csrfToken": csrf}

    @router.get("/auth/session", response_model=SessionStatus)
    async def auth_session(request: Request):
        session = security.authenticate_request(request)
        return {"authenticated": bool(session), "csrfToken": session["csrf"] if session else None}

    @router.post("/auth/logout", response_model=LogoutResult)
    async def logout(response: Response):
        security.clear_session_cookie(response)
        return {"authenticated": False}

    @router.get("/system/status", response_model=SystemStatus, response_model_exclude_unset=True)
    async def system_status():
        return process_status()

    @router.get("/system/version", response_model=SystemVersion)
    async def version():
        return {"version": active_version(), "architecture": "FastAPI + SQLite WAL"}

    @router.get("/logs", response_model=LogPage)
    async def logs(
        level: Optional[str] = None,
        category: Optional[str] = None,
        cursor: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        limit: int = 100,
    ):
        bounded = max(1, min(int(limit), 500))
        records = list(reversed(log_buffer_handler.buffer))
        if level and level.lower() == "problems":
            records = [item for item in records if item["level"] in {"WARNING", "ERROR", "CRITICAL"}]
        elif level:
            records = [item for item in records if item["level"] == level.upper()]
        if category:
            records = [
                item for item in records if item["category"].startswith(category)
            ]
        window_start = _log_moment(since)
        window_end = _log_moment(until)
        if window_start or window_end:
            def inside(item: dict) -> bool:
                moment = _log_moment(item["timestamp"])
                if moment is None:
                    return False
                if window_start and moment < window_start:
                    return False
                return not (window_end and moment > window_end)

            records = [item for item in records if inside(item)]
        if cursor:
            records = [item for item in records if item["timestamp"] < cursor]
        page = records[:bounded]
        return {
            "items": page,
            "nextCursor": page[-1]["timestamp"] if len(records) > len(page) else None,
        }

    return router

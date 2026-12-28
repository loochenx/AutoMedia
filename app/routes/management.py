from collections.abc import Callable
from datetime import datetime
import hashlib
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response

from app.contracts.management import (
    AccountStatus, AccountChange, LoginPayload, LoginResult, LogPage, LogoutResult, SessionStatus, SystemStatus, SystemVersion,
)
from app.log_buffer import log_buffer_handler
from app.console_account import revoke
from app.security import SESSION_COOKIE, SecurityManager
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


_LOG_CURSOR = re.compile(r"lg1_([0-9a-f]{32})_([1-9][0-9]{0,17})")


def _log_cursor(cursor: str | None, records: list[dict]) -> tuple[int | None, datetime | None]:
    if not cursor:
        return None, None
    if len(cursor) > 64:
        raise HTTPException(400, "日志分页标记无效，请重新读取。")
    match = _LOG_CURSOR.fullmatch(cursor)
    if match is None:
        # Prior releases handed callers an ISO timestamp instead of a token.
        legacy = _log_moment(cursor)
        if legacy is None:
            raise HTTPException(400, "日志分页标记无效，请重新读取。")
        return None, legacy
    generation, sequence_text = match.groups()
    sequence = int(sequence_text)
    newest = records[0].get("_sequence", 0) if records else 0
    oldest = records[-1].get("_sequence", 0) if records else 0
    if generation != log_buffer_handler.generation or not oldest <= sequence <= newest:
        raise HTTPException(409, "日志分页已失效，请重新读取。")
    return sequence, None


def _file_review_scope(csrf: str) -> str:
    # A domain-separated, non-credential token; the random 256-bit CSRF secret
    # is never persisted in browser history or storage.
    return hashlib.sha256(b"AutoMedia/file-review/scope/v1\0" + csrf.encode()).hexdigest()


def create_router(security: SecurityManager, process_status: Callable[[], dict]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.post("/auth/login", response_model=LoginResult)
    def login(payload: LoginPayload, request: Request, response: Response):
        if (request.headers.get("content-type", "").split(";")[0].lower().strip() != "application/json"
                or request.headers.get("sec-fetch-site") == "cross-site"):
            raise HTTPException(403, "请从本站登录")
        client = security.client_key(request)
        with security.rate_limiter.attempt(client):
            account = security.verified_account(payload.username, payload.password.get_secret_value())
            if not account:
                security.rate_limiter.record_failure(client)
                raise HTTPException(401, "用户名或密码错误")
            security.rate_limiter.reset(client)
        token, csrf = security.create_session(payload.remember, account)
        security.set_session_cookie(response, token, request, payload.remember)
        return {"authenticated": True, "csrfToken": csrf, "fileReviewScope": _file_review_scope(csrf)}

    @router.get("/auth/session", response_model=SessionStatus)
    def auth_session(request: Request):
        session = security.authenticate_request(request)
        return {"authenticated": bool(session), "csrfToken": session["csrf"] if session else None,
                "fileReviewScope": _file_review_scope(session["csrf"]) if session else None}

    @router.post("/auth/logout", response_model=LogoutResult)
    def logout(request: Request, response: Response):
        revoke(request.cookies[SESSION_COOKIE], request.state.session["exp"])
        security.clear_session_cookie(response, request)
        return {"authenticated": False}

    @router.get("/auth/account", response_model=AccountStatus)
    def account():
        return {"username": security.username}

    @router.post("/auth/account", response_model=LogoutResult)
    def change_account(payload: AccountChange, request: Request, response: Response):
        client = "account:" + security.client_key(request)
        with security.rate_limiter.attempt(client):
            try:
                security.change_account(request.cookies[SESSION_COOKIE], payload.currentPassword.get_secret_value(),
                                        payload.username.strip(),
                                        payload.newPassword.get_secret_value() if payload.newPassword is not None else None)
            except HTTPException as exc:
                if exc.status_code == 403:
                    security.rate_limiter.record_failure(client)
                raise
            security.rate_limiter.reset(client)
        security.clear_session_cookie(response, request)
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
        records = log_buffer_handler.newest_first()
        # Capture unfiltered event bounds from the same in-memory snapshot; an
        # empty filtered page is not proof that an older failure never occurred.
        oldest_event = records[-1]["timestamp"] if records else None
        newest_event = records[0]["timestamp"] if records else None
        sequence, legacy_moment = _log_cursor(cursor, records)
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
        if sequence is not None:
            records = [item for item in records if item.get("_sequence", 0) < sequence]
        elif legacy_moment is not None:
            records = [item for item in records
                       if (moment := _log_moment(item["timestamp"])) is not None and moment < legacy_moment]
        page = records[:bounded]
        return {
            "items": page,
            "oldestEventAt": oldest_event,
            "newestEventAt": newest_event,
            "nextCursor": (page[-1].get("eventId") or page[-1]["timestamp"]) if len(records) > len(page) else None,
        }

    return router

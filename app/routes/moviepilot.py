"""Only the MoviePilot routes actually observed in Rex are exposed."""

import json
import re
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api_utils import redacted_http_error
from app.application.player_access import PlayerAccess
from app.application.subscription_commands import SubscriptionCommands, SubscriptionConflict, player_item
from app.contracts.api_console import PlayerSubscriptionSettingsResponse, StatusResult
from app.contracts.moviepilot import MoviePilotSubscriptionError, parse_moviepilot_subscription
from app.security import SecurityManager


_USER = re.compile(r"/api/v1/subscribe/user/[^/]+")
_MEDIA = re.compile(r"/api/v1/subscribe/media/[^/]+")


def is_player_route(method: str, path: str) -> bool:
    return bool(
        (method == "POST" and path in {"/api/v1/login/access-token", "/api/v1/subscribe/"})
        or (method == "GET" and _USER.fullmatch(path))
        or (method in {"GET", "DELETE"} and _MEDIA.fullmatch(path))
    )


class PlayerSettings(BaseModel):
    enabled: bool
    allowRemove: bool = False


def create_router(services: Any, security: SecurityManager) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    def access():
        return PlayerAccess(services.db_conn.connection(), security)

    async def require_player(request: Request):
        access().authenticate(request)

    async def limited_body(request: Request) -> bytearray:
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 16384:
                raise HTTPException(413, "请求过大")
            raw.extend(chunk)
        return raw

    async def body(request: Request):
        raw = await limited_body(request)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(422, "请求须为 JSON 对象") from None
        if not isinstance(result, dict):
            raise HTTPException(422, "请求须为 JSON 对象")
        return result

    def identity(request: Request, media_key: str):
        if re.fullmatch(r"tmdb:[1-9][0-9]{0,18}", media_key) is None:
            raise HTTPException(422, "不支持的媒体身份")
        tmdb_id = int(media_key[5:])
        if tmdb_id > 2**63 - 1 or set(request.query_params) - {"season"}:
            raise HTTPException(422, "不支持的媒体范围")
        seasons = request.query_params.getlist("season")
        if not seasons:
            return tmdb_id, None
        if len(seasons) != 1 or re.fullmatch(r"0|[1-9][0-9]{0,18}", seasons[0]) is None:
            raise HTTPException(422, "须指定一个有效季号")
        season = int(seasons[0])
        if season > 2**63 - 1:
            raise HTTPException(422, "季号超出范围")
        return tmdb_id, season

    @router.post("/login/access-token")
    async def login(request: Request):
        access().require_enabled()
        if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "application/x-www-form-urlencoded":
            raw = await limited_body(request)
            form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            values = {key: value[0] for key, value in form.items() if len(value) == 1}
        else:
            values = await body(request)
        return await run_in_threadpool(access().login, request, values.get("username"), values.get("password"))

    @router.get("/subscribe/user/{username}", dependencies=[Depends(require_player)])
    async def listing(username: str):
        if username != security.username:
            return []
        return [player_item(item) for item in SubscriptionCommands(services.db_conn.connection()).player_items()]

    @router.post("/subscribe/", dependencies=[Depends(require_player)])
    async def create(request: Request):
        try:
            parsed = parse_moviepilot_subscription(await body(request))
            identifier = SubscriptionCommands(services.db_conn.connection()).add_player(parsed)
        except MoviePilotSubscriptionError as exc:
            raise redacted_http_error(422, exc) from None
        except SubscriptionConflict as exc:
            raise redacted_http_error(409, exc) from None
        return {"success": True, "message": None, "data": {"id": identifier}}

    @router.get("/subscribe/media/{media_key}", dependencies=[Depends(require_player)])
    async def lookup(request: Request, media_key: str):
        tmdb_id, season = identity(request, media_key)
        try:
            item = SubscriptionCommands(services.db_conn.connection()).player_lookup(tmdb_id, season)
        except SubscriptionConflict as exc:
            raise redacted_http_error(409, exc) from None
        return player_item(item)

    @router.delete("/subscribe/media/{media_key}", dependencies=[Depends(require_player)])
    async def remove(request: Request, media_key: str):
        if not access().settings()["allowRemove"]:
            raise HTTPException(403, "播放器取消订阅未启用")
        tmdb_id, season = identity(request, media_key)
        try:
            SubscriptionCommands(services.db_conn.connection()).remove_player(tmdb_id, season)
        except SubscriptionConflict as exc:
            raise redacted_http_error(409, exc) from None
        return {"success": True, "message": None, "data": {}}

    @router.get("/player-subscriptions", response_model=PlayerSubscriptionSettingsResponse, response_model_exclude_unset=True)
    async def settings():
        return access().settings()

    @router.put("/player-subscriptions", response_model=PlayerSubscriptionSettingsResponse, response_model_exclude_unset=True)
    async def configure(payload: PlayerSettings):
        return access().configure(payload.enabled, payload.allowRemove)

    @router.delete("/player-subscriptions/sessions", response_model=StatusResult, response_model_exclude_unset=True)
    async def revoke():
        access().revoke_all()
        return {"status": "revoked"}

    return router

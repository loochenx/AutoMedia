from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from app.api_utils import redacted_http_error
from app.config import TMDB_API_BASE_URL_CHOICES, CredentialStore
from app.services.pansou import PansouSearchEngine
from app.services.settings import SettingsApplicationService
from app.services.tmdb import TMDBClient


class SettingsSave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inventory: Optional[Dict[str, Any]] = None
    tmdbAPIKey: Optional[str] = None
    redirectBaseURL: Optional[str] = None
    tmdbAPIBaseURL: Optional[str] = None
    tmdbUseProxy: Optional[bool] = None
    pansouAPIAddress: Optional[str] = None
    pansouToken: Optional[str] = None
    monitoredTgChannels: Optional[str] = None
    strReplaceRules: Optional[List[Dict[str, Any]]] = None
    httpProxy: Optional[str] = None
    tempDir: Optional[str] = None
    targetDir: Optional[str] = None
    localMediaRoot: Optional[str] = None
    enableTgNotify: Optional[bool] = None
    enableTgIntake: Optional[bool] = None
    tgBotToken: Optional[str] = None
    tgChatId: Optional[str] = None
    clearTMDBAPIKey: bool = False
    clearTgBotToken: bool = False
    clearPansouToken: bool = False
    telegramAPIId: Optional[str] = None
    telegramAPIHash: Optional[str] = None
    clearTelegramAPICredentials: bool = False
    resourcePrewarmScope: Optional[str] = None
    organizeDedupeRule: Optional[str] = None
    jobRetentionDays: Optional[int] = None
    taskEventRetentionDays: Optional[int] = None
    logBufferSize: Optional[int] = None
    assetDelivery: Optional[Dict[str, Any]] = None
    drivembyObservation: Optional[Dict[str, Any]] = None
    drivembyUsername: Optional[str] = None
    drivembyConnectionPassword: Optional[str] = None
    clearDrivembyConnection: bool = False


class TMDBTest(BaseModel):
    tmdbAPIKey: Optional[str] = None
    httpProxy: Optional[str] = None
    tmdbAPIBaseURL: Optional[str] = None


class PansouTest(BaseModel):
    pansouAPIAddress: str
    pansouToken: Optional[str] = None


class TelegramTest(BaseModel):
    tgBotToken: Optional[str] = None
    tgChatId: str
    httpProxy: Optional[str] = None


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings")

    @router.get("")
    async def settings():
        return {
            "assetDelivery": services.config.assetDelivery,
            "drivembyObservation": services.config.drivembyObservation,
            "inventory": services.config.inventory,
            "tmdbAPIKeyConfigured": bool(CredentialStore.get("tmdb.api_key")),
            "redirectBaseURL": services.config.redirectBaseURL,
            "tmdbAPIBaseURL": services.config.tmdbAPIBaseURL,
            # A value already in config.json that is not one of the two
            # official hosts stays selectable instead of being dropped.
            "tmdbAPIBaseURLChoices": sorted(
                {*TMDB_API_BASE_URL_CHOICES, services.config.tmdbAPIBaseURL},
                key=lambda url: (
                    TMDB_API_BASE_URL_CHOICES.index(url)
                    if url in TMDB_API_BASE_URL_CHOICES
                    else len(TMDB_API_BASE_URL_CHOICES)
                ),
            ),
            "tmdbUseProxy": services.config.tmdbUseProxy,
            "pansouAPIAddress": services.config.pansouAPIAddress,
            "pansouTokenConfigured": bool(CredentialStore.get("pansou.api_token")),
            "monitoredTgChannels": services.config.monitoredTgChannels,
            "strReplaceRules": services.config.strReplaceRules,
            "httpProxy": services.config.httpProxy,
            "tempDir": services.config.tempDir,
            "targetDir": services.config.targetDir,
            "localMediaRoot": services.config.localMediaRoot,
            "enableTgNotify": services.config.enableTgNotify,
            "enableTgIntake": services.config.enableTgIntake,
            "tgBotTokenConfigured": bool(CredentialStore.get("telegram.bot.token")),
            "tgChatId": CredentialStore.get("telegram.bot.chat.default") or "",
            "telegramUserAPIConfigured": bool(
                CredentialStore.get("telegram.user.api_id")
                and CredentialStore.get("telegram.user.api_hash")
            ),
            "resourcePrewarmScope": services.config.resourcePrewarmScope,
            "organizeDedupeRule": services.config.organizeDedupeRule,
            "jobRetentionDays": services.config.jobRetentionDays,
            "taskEventRetentionDays": services.config.taskEventRetentionDays,
            "logBufferSize": services.config.logBufferSize,
            "drivembyConnectionConfigured": bool(CredentialStore.get("drivemby.access_token")
                                                  and CredentialStore.get("drivemby.user_id")),
        }


    async def _save(payload: SettingsSave):
        values = payload.model_dump(exclude_unset=True)
        try:
            _, warning = await SettingsApplicationService(services).update(values)
        except ValueError as exc:
            raise redacted_http_error(400, exc) from exc
        return {"status": "warning" if warning else "ok", "message": warning}

    @router.post("")
    async def save(payload: SettingsSave):
        return await _save(payload)

    @router.patch("")
    async def patch(payload: SettingsSave):
        return await _save(payload)

    @router.post("/test/tmdb")
    async def test_tmdb(payload: TMDBTest):
        key = (payload.tmdbAPIKey or CredentialStore.get("tmdb.api_key") or "").strip()
        if not key: raise HTTPException(400, "TMDB API Key 不能为空")
        base_url = (payload.tmdbAPIBaseURL or services.config.tmdbAPIBaseURL or "").strip()
        if not await TMDBClient(key, payload.httpProxy, base_url).ping(): raise HTTPException(400, "TMDB 连接或密钥验证失败")
        return {"status": "success", "message": "TMDB 连接成功"}

    @router.post("/test/pansou")
    async def test_pansou(payload: PansouTest):
        if not payload.pansouAPIAddress.strip(): raise HTTPException(400, "盘搜地址不能为空")
        token = (payload.pansouToken or CredentialStore.get("pansou.api_token") or "").strip()
        engine = PansouSearchEngine(payload.pansouAPIAddress.strip(), None, token)
        try: result = await engine.health()
        except Exception as exc: raise HTTPException(400, "盘搜连接失败") from exc
        return {
            "status": "success", "message": "盘搜健康检查成功",
            "authEnabled": bool(result.get("auth_enabled", result.get("authEnabled", False))),
            "channelCount": int(result.get("channels_count", result.get("channelCount", 0)) or 0),
            "pluginCount": int(result.get("plugin_count", result.get("pluginCount", 0)) or 0),
        }

    @router.post("/test/telegram")
    async def test_telegram(payload: TelegramTest):
        token = (payload.tgBotToken or CredentialStore.get("telegram.bot.token") or "").strip()
        if not token or not payload.tgChatId.strip(): raise HTTPException(400, "Bot Token 和 Chat ID 不能为空")
        async with httpx.AsyncClient(proxy=payload.httpProxy, timeout=10.0) as client:
            response = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": payload.tgChatId.strip(), "text": "AutoMedia 通知测试"})
            if response.status_code != 200: raise HTTPException(400, "Telegram 发送失败")
        return {"status": "success", "message": "Telegram 测试消息已发送"}

    return router

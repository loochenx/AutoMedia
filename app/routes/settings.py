import asyncio
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from app.api_utils import redacted_http_error
from app.config import TMDB_API_BASE_URL_CHOICES, CredentialStore
from app.contracts.api_console import (
    PansouTestResult,
    ServiceTestResult,
    SettingsResponse,
    SettingsSaveResult,
)
from app.services.notify import valid_bot_token
from app.services.pansou import PansouSearchEngine, PansouSearchError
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


def _pansou_names(health: dict[str, Any]) -> dict[str, list[str]]:
    """Older PanSou servers expose only counts. Never echo raw channel/plugin objects."""
    names: dict[str, list[str]] = {}
    for key in ("plugin", "channel"):
        values = health.get(f"{key}s", health.get(f"{key}_names"))
        if not isinstance(values, list):
            continue
        labels = []
        for item in values:
            if isinstance(item, dict):
                item = item.get("name") or item.get("title") or item.get("username")
            if isinstance(item, str):
                label = item.strip()
                if label and label.isprintable() and "://" not in label:
                    labels.append(label)
        names[f"{key}s"] = list(dict.fromkeys(labels))
    return names


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings")

    @router.get("", response_model=SettingsResponse, response_model_exclude_unset=True)
    async def settings():
        return {
            "assetDelivery": services.config.assetDelivery,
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
        }


    async def _save(payload: SettingsSave):
        values = payload.model_dump(exclude_unset=True)
        try:
            _, warning = await SettingsApplicationService(services).update(values)
        except ValueError as exc:
            raise redacted_http_error(400, exc) from exc
        return {"status": "warning" if warning else "ok", "message": warning}

    @router.post("", response_model=SettingsSaveResult, response_model_exclude_unset=True)
    async def save(payload: SettingsSave):
        return await _save(payload)

    @router.patch("", response_model=SettingsSaveResult, response_model_exclude_unset=True)
    async def patch(payload: SettingsSave):
        return await _save(payload)

    @router.post("/test/tmdb", response_model=ServiceTestResult, response_model_exclude_unset=True)
    async def test_tmdb(payload: TMDBTest):
        saved_base = (services.config.tmdbAPIBaseURL or "").strip().rstrip("/")
        base_url = (payload.tmdbAPIBaseURL or services.config.tmdbAPIBaseURL or "").strip()
        use_saved = (base_url.rstrip("/") in {saved_base, *TMDB_API_BASE_URL_CHOICES}
                     and (not payload.httpProxy or payload.httpProxy == services.http_proxy))
        key = (payload.tmdbAPIKey or (CredentialStore.get("tmdb.api_key") if use_saved else "") or "").strip()
        if not key: raise HTTPException(400, "TMDB API Key 不能为空")
        if not await TMDBClient(key, payload.httpProxy, base_url).ping(reuse=False): raise HTTPException(400, "TMDB 连接或密钥验证失败")
        return {"status": "success", "message": "TMDB 连接成功"}

    @router.post("/test/pansou", response_model=PansouTestResult, response_model_exclude_unset=True)
    async def test_pansou(payload: PansouTest):
        if not payload.pansouAPIAddress.strip(): raise HTTPException(400, "盘搜地址不能为空")
        same_address = payload.pansouAPIAddress.strip().rstrip("/") == (services.config.pansouAPIAddress or "").strip().rstrip("/")
        token = (payload.pansouToken or (CredentialStore.get("pansou.api_token") if same_address else "") or "").strip()
        engine = PansouSearchEngine(payload.pansouAPIAddress.strip(), services.http_proxy, token)
        try:
            async with asyncio.timeout(10):
                health = await engine.health(reuse=False)
                result = health.get("data", health)
                if not isinstance(result, dict):
                    raise ValueError("invalid health response")
                names = _pansou_names(result)
                channels = int(result.get("channels_count", result.get("channelCount", len(names.get("channels", [])))) or 0)
                plugins = int(result.get("plugin_count", result.get("pluginCount", len(names.get("plugins", [])))) or 0)
        except TimeoutError as exc:
            raise HTTPException(504, "盘搜连接超时") from exc
        except httpx.InvalidURL as exc:
            raise HTTPException(400, "盘搜地址无效") from exc
        except (ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(502, "盘搜健康检查返回了无效数据") from exc
        except PansouSearchError as exc:
            detail = f"盘搜返回 HTTP {exc.status_code}" if exc.status_code else "盘搜连接失败"
            raise HTTPException(400, detail) from exc
        return {
            "status": "success", "message": "盘搜健康检查成功",
            "authEnabled": bool(result.get("auth_enabled", result.get("authEnabled", False))),
            "channelCount": channels,
            "pluginCount": plugins,
            **names,
        }

    @router.post("/test/telegram", response_model=ServiceTestResult, response_model_exclude_unset=True)
    async def test_telegram(payload: TelegramTest):
        proxy = (payload.httpProxy or "").strip() or None
        token = payload.tgBotToken
        if not token:
            if proxy and proxy != (services.http_proxy or "").strip():
                raise HTTPException(400, "更换代理后，请重新填写 Bot Token")
            token = CredentialStore.get("telegram.bot.token")
        if not token or not payload.tgChatId.strip():
            raise HTTPException(400, "Bot Token 和 Chat ID 不能为空")
        if not valid_bot_token(token):
            raise HTTPException(400, "Bot Token 格式无效")
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(proxy=proxy, timeout=10.0) as client:
                response = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": payload.tgChatId.strip(), "text": "AutoMedia 通知测试"})
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise HTTPException(504, "Telegram 连接超时") from exc
        except (ValueError, httpx.RequestError, httpx.InvalidURL) as exc:
            raise HTTPException(400, "无法连接 Telegram，请检查网络和代理设置") from exc
        if response.status_code != 200:
            reason = {
                400: "请检查 Chat ID 并先向机器人发送消息",
                401: "Bot Token 无效", 403: "机器人没有发送权限", 429: "请求过于频繁",
            }.get(response.status_code, "服务暂时不可用")
            raise HTTPException(400, f"Telegram 返回 HTTP {response.status_code}，{reason}")
        return {"status": "success", "message": "Telegram 测试消息已发送"}

    return router

from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.config import AppConfig, CredentialStore
from app.services.pansou import PansouSearchEngine
from app.services.tmdb import TMDBClient


class SettingsSave(BaseModel):
    tmdbAPIKey: Optional[str] = None
    redirectBaseURL: str
    pansouAPIAddress: Optional[str] = None
    pansouToken: Optional[str] = None
    monitoredTgChannels: Optional[str] = None
    strmMode: str = "incremental"
    strReplaceRules: List[Dict[str, Any]] = []
    httpProxy: Optional[str] = None
    tempDir: str = "/115暂存"
    targetDir: str = "/Media"
    localMediaRoot: str = "/media"
    scrapeMode: str = "emby"
    enableTgNotify: bool = True
    tgBotToken: Optional[str] = None
    tgChatId: Optional[str] = None
    clearTMDBAPIKey: bool = False
    clearTgBotToken: bool = False
    clearPansouToken: bool = False
    telegramAPIId: Optional[str] = None
    telegramAPIHash: Optional[str] = None
    clearTelegramAPICredentials: bool = False
    resourcePrewarmScope: str = "subscriptions"


class TMDBTest(BaseModel):
    tmdbAPIKey: Optional[str] = None
    httpProxy: Optional[str] = None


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
    def settings():
        return {
            "tmdbAPIKeyConfigured": bool(CredentialStore.get("tmdb.api_key")),
            "redirectBaseURL": services.config.redirectBaseURL,
            "pansouAPIAddress": services.config.pansouAPIAddress,
            "pansouTokenConfigured": bool(CredentialStore.get("pansou.api_token")),
            "monitoredTgChannels": services.config.monitoredTgChannels,
            "strmMode": services.config.strmMode,
            "strReplaceRules": services.config.strReplaceRules,
            "httpProxy": services.config.httpProxy,
            "tempDir": services.config.tempDir,
            "targetDir": services.config.targetDir,
            "localMediaRoot": services.config.localMediaRoot,
            "scrapeMode": services.config.scrapeMode,
            "enableTgNotify": services.config.enableTgNotify,
            "tgBotTokenConfigured": bool(CredentialStore.get("telegram.bot.token")),
            "tgChatId": CredentialStore.get("telegram.bot.chat.default") or "",
            "telegramUserAPIConfigured": bool(
                CredentialStore.get("telegram.user.api_id")
                and CredentialStore.get("telegram.user.api_hash")
            ),
            "resourcePrewarmScope": services.config.resourcePrewarmScope,
        }

    @router.post("")
    async def save(payload: SettingsSave):
        new_tmdb = (payload.tmdbAPIKey or "").strip()
        current_tmdb = CredentialStore.get("tmdb.api_key")
        effective_tmdb = new_tmdb or (None if payload.clearTMDBAPIKey else current_tmdb)
        warning = None
        if new_tmdb and not await TMDBClient(new_tmdb, payload.httpProxy).ping():
            warning = "TMDB 连接验证失败，配置已保存，请检查 Key 或代理"
        AppConfig(
            redirectBaseURL=payload.redirectBaseURL,
            tmdbAPIKey=effective_tmdb,
            strReplaceRules=payload.strReplaceRules,
            strmMode=payload.strmMode,
            pansouAPIAddress=payload.pansouAPIAddress,
            monitoredTgChannels=payload.monitoredTgChannels,
            httpProxy=payload.httpProxy,
            tempDir=payload.tempDir,
            targetDir=payload.targetDir,
            localMediaRoot=payload.localMediaRoot,
            scrapeMode=payload.scrapeMode,
            enableTgNotify=payload.enableTgNotify,
            resourcePrewarmScope=payload.resourcePrewarmScope,
        ).save()
        if new_tmdb: CredentialStore.set("tmdb.api_key", new_tmdb)
        elif payload.clearTMDBAPIKey: CredentialStore.delete("tmdb.api_key")
        new_token = (payload.tgBotToken or "").strip()
        if new_token: CredentialStore.set("telegram.bot.token", new_token)
        elif payload.clearTgBotToken: CredentialStore.delete("telegram.bot.token")
        pansou_token = (payload.pansouToken or "").strip()
        if pansou_token: CredentialStore.set("pansou.api_token", pansou_token)
        elif payload.clearPansouToken: CredentialStore.delete("pansou.api_token")
        api_id = (payload.telegramAPIId or "").strip()
        api_hash = (payload.telegramAPIHash or "").strip()
        if api_id or api_hash:
            if not api_id.isdigit() or len(api_hash) < 20:
                raise HTTPException(400, "Telegram API ID 或 API Hash 格式无效")
            CredentialStore.set("telegram.user.api_id", api_id)
            CredentialStore.set("telegram.user.api_hash", api_hash)
        elif payload.clearTelegramAPICredentials:
            CredentialStore.delete("telegram.user.api_id")
            CredentialStore.delete("telegram.user.api_hash")
        if payload.tgChatId is not None:
            if payload.tgChatId.strip(): CredentialStore.set("telegram.bot.chat.default", payload.tgChatId.strip())
            else: CredentialStore.delete("telegram.bot.chat.default")
        services.reload_config()
        return {"status": "warning" if warning else "ok", "message": warning}

    @router.post("/test/tmdb")
    async def test_tmdb(payload: TMDBTest):
        key = (payload.tmdbAPIKey or CredentialStore.get("tmdb.api_key") or "").strip()
        if not key: raise HTTPException(400, "TMDB API Key 不能为空")
        if not await TMDBClient(key, payload.httpProxy).ping(): raise HTTPException(400, "TMDB 连接或密钥验证失败")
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
            response = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": payload.tgChatId.strip(), "text": "MediaVault 通知测试"})
            if response.status_code != 200: raise HTTPException(400, "Telegram 发送失败")
        return {"status": "success", "message": "Telegram 测试消息已发送"}

    return router

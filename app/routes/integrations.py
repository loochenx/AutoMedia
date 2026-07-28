import uuid
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api_utils import to_camel
from app.services.emby import EmbyClient
from app.services.pan115 import OpenListClient, Pan115Client, make_drive_client
from app.services.pan115_guard import Pan115GuardRegistry
from app.services.pan115_qr import Pan115QRLogin


logger = logging.getLogger("routes.integrations")


class DriveCreate(BaseModel):
    name: str
    kind: str
    pan115: Optional[Dict[str, Any]] = None
    openlist: Optional[Dict[str, Any]] = None


class DriveUpdate(BaseModel):
    name: Optional[str] = None
    cookie: Optional[str] = None
    clearCookie: bool = False


class ServerCreate(BaseModel):
    id: Optional[str] = None
    name: str
    kind: str = "emby"
    url: str
    apiKey: Optional[str] = None
    redirectPort: int = 11580
    isDefault: bool = True


class ServerUpdate(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    apiKey: Optional[str] = None
    clearApiKey: bool = False


class MappingUpdate(BaseModel):
    serverId: str
    libraryId: str
    libraryName: str


class NotifyCreate(BaseModel):
    id: Optional[str] = None
    kind: str
    name: str
    routePattern: str = "*"
    enabled: bool = True


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.get("/drives")
    def drives():
        result = []
        for drive in services.db_cloud_repo.fetch_all():
            configs = drive.pop("configs", {})
            item = to_camel(drive)
            item["cookieConfigured"] = bool(configs.get("cookie"))
            item["tokenConfigured"] = bool(configs.get("token") or configs.get("access_token") or configs.get("authorization"))
            result.append(item)
        return result

    @router.post("/drives")
    async def add_drive(payload: DriveCreate):
        drive_id = str(uuid.uuid4())
        if payload.kind == "pan115":
            configs = payload.pan115 or {}
            client = Pan115Client(drive_id, payload.name, configs, services.http_proxy)
        elif payload.kind == "openlist":
            configs = payload.openlist or {}
            client = OpenListClient(drive_id, payload.name, configs, services.http_proxy)
        else:
            raise HTTPException(400, "不支持的云盘类型")
        if not await client.ping(): raise HTTPException(400, "云盘连接或凭证验证失败")
        services.db_cloud_repo.add({"id": drive_id, "name": payload.name, "kind": payload.kind, "configs": configs, "is_default": True})
        return {"id": drive_id, "name": payload.name, "kind": payload.kind, "isDefault": True, "cookieConfigured": bool(configs.get("cookie")), "tokenConfigured": bool(configs.get("token"))}

    @router.put("/drives/{drive_id}")
    async def update_drive(drive_id: str, payload: DriveUpdate):
        drive = next((item for item in services.db_cloud_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive: raise HTTPException(404, "云盘不存在")
        configs = dict(drive["configs"])
        if payload.clearCookie: configs.pop("cookie", None)
        elif payload.cookie and payload.cookie.strip(): configs["cookie"] = payload.cookie.strip()
        drive["name"] = payload.name or drive["name"]; drive["configs"] = configs
        services.db_cloud_repo.add(drive)
        await Pan115GuardRegistry.reset(drive_id)
        return {"status": "ok", "cookieConfigured": bool(configs.get("cookie"))}

    @router.delete("/drives/{drive_id}")
    async def delete_drive(drive_id: str):
        services.db_cloud_repo.delete(drive_id); await Pan115GuardRegistry.reset(drive_id)
        return {"status": "ok"}

    @router.post("/drives/{drive_id}/test")
    async def test_drive(drive_id: str):
        drive = next((item for item in services.db_cloud_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive: raise HTTPException(404, "云盘不存在")
        return {"ok": await make_drive_client(drive, drive["configs"], services.http_proxy).ping()}

    @router.get("/drives/115/risk-status")
    def risk_status():
        stored = [to_camel(dict(row)) for row in services.db_conn.execute("SELECT * FROM pan115_runtime_state ORDER BY drive_id").fetchall()]
        live = {item["driveId"]: item for item in Pan115GuardRegistry.statuses()}
        return [live.get(item["driveId"], item) for item in stored]

    @router.get("/drives/115/folders")
    async def folders(cid: str = "0", drive_id: Optional[str] = None):
        drives = [item for item in services.db_cloud_repo.fetch_all() if item["kind"] == "pan115"]
        drive = next((item for item in drives if item["id"] == drive_id), None) if drive_id else None
        drive = drive or (drives[0] if drives else None)
        if not drive: raise HTTPException(400, "未配置 115 云盘")
        return await Pan115Client(drive["id"], drive["name"], drive["configs"], services.http_proxy).folders(cid)

    @router.get("/drives/115/qrcode/token")
    async def qr_token(app: str = "tv"):
        try:
            return await Pan115QRLogin.get_token(app, services.http_proxy)
        except Exception as exc:
            logger.error("115 QR token request failed: %s", exc)
            raise HTTPException(500, "获取 115 扫码 Token 失败") from exc

    @router.get("/drives/115/qrcode/status")
    async def qr_status(uid: str, time: int, sign: str, app: str = "tv"):
        try:
            return await Pan115QRLogin.poll_status_only(uid, time, sign, app, services.http_proxy)
        except Exception as exc:
            logger.error("115 QR status request failed: %s", exc)
            raise HTTPException(500, "查询 115 扫码状态失败") from exc

    @router.post("/drives/115/qrcode/cookie")
    async def qr_cookie(uid: str, time: int, sign: str, app: str = "tv"):
        try:
            return await Pan115QRLogin.exchange_cookie(uid, time, sign, app, services.http_proxy)
        except Exception as exc:
            logger.error("115 QR cookie exchange failed: %s", exc)
            raise HTTPException(500, "115 扫码换取 Cookie 失败") from exc

    @router.get("/servers")
    def servers():
        result = []
        for server in services.db_media_repo.fetch_all():
            configured = bool(server.pop("api_key", None)); item = to_camel(server); item["apiKeyConfigured"] = configured; result.append(item)
        return result

    @router.post("/servers")
    async def add_server(payload: ServerCreate):
        client = EmbyClient("test", payload.name, payload.url, payload.apiKey, services.http_proxy)
        if not await client.ping(): raise HTTPException(400, "媒体服务器连接或 API Key 验证失败")
        server = {"id": payload.id or str(uuid.uuid4()), "name": payload.name, "kind": payload.kind, "url": payload.url.rstrip("/"), "api_key": payload.apiKey, "redirect_port": payload.redirectPort, "is_default": payload.isDefault}
        services.db_media_repo.add(server); services.reload_config()
        return {"status": "ok", "id": server["id"], "apiKeyConfigured": bool(payload.apiKey)}

    @router.put("/servers/{server_id}")
    async def update_server(server_id: str, payload: ServerUpdate):
        server = next((item for item in services.db_media_repo.fetch_all() if item["id"] == server_id), None)
        if not server: raise HTTPException(404, "媒体服务器不存在")
        server["name"] = payload.name or server["name"]; server["url"] = (payload.url or server["url"]).rstrip("/")
        if payload.clearApiKey: server["api_key"] = None
        elif payload.apiKey and payload.apiKey.strip(): server["api_key"] = payload.apiKey.strip()
        if not await EmbyClient(server_id, server["name"], server["url"], server.get("api_key"), services.http_proxy).ping(): raise HTTPException(400, "更新后的媒体服务器配置无法连接")
        services.db_media_repo.add(server); services.reload_config()
        return {"status": "ok", "apiKeyConfigured": bool(server.get("api_key"))}

    @router.delete("/servers/{server_id}")
    def delete_server(server_id: str):
        services.db_media_repo.delete(server_id); services.reload_config(); return {"status": "ok"}

    @router.get("/servers/{server_id}/libraries")
    async def server_libraries(server_id: str):
        server = next((item for item in services.db_media_repo.fetch_all() if item["id"] == server_id), None)
        if not server: raise HTTPException(404, "媒体服务器不存在")
        return [item.to_dict() for item in await services.pipeline.library_sync.client_for(server).libraries()]

    @router.get("/library-mappings")
    def mappings(): return to_camel(services.pipeline.snapshots.mappings())

    @router.put("/library-mappings/{category}")
    def save_mapping(category: str, payload: MappingUpdate):
        if category not in {"电影", "剧集", "动漫", "综艺"}: raise HTTPException(400, "分类无效")
        services.pipeline.snapshots.upsert_mapping({"server_id": payload.serverId, "category": category, "library_id": payload.libraryId, "library_name": payload.libraryName, "local_root": services.config.localMediaRoot})
        return {"status": "ok"}

    @router.get("/notify_channels")
    def notifications(): return to_camel(services.db_notify_repo.fetch_all())

    @router.post("/notify_channels")
    def add_notification(payload: NotifyCreate):
        channel_id = payload.id or str(uuid.uuid4()); services.db_notify_repo.add({"id": channel_id, "kind": payload.kind, "name": payload.name, "route_pattern": payload.routePattern, "enabled": payload.enabled}); return {"status": "ok", "id": channel_id}

    @router.delete("/notify_channels/{channel_id}")
    def delete_notification(channel_id: str): services.db_notify_repo.delete(channel_id); return {"status": "ok"}

    return router

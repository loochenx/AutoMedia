import uuid
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException, Response
from pydantic import BaseModel

from app.api_utils import to_camel
from app.domain import is_115_share, transfer_label, transfer_type_for_url
from app.services.emby import EmbyClient
from app.services.pan115 import (
    OpenListClient,
    Pan115AccessCodeError,
    Pan115Client,
    Pan115ShareReceiveRejectedError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
    make_drive_client,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115GuardRegistry,
)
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
    loginApp: Optional[str] = None
    credentialSource: Optional[str] = None
    userAgent: Optional[str] = None
    clearCookie: bool = False
    clearUserAgent: bool = False


class TransferTestPayload(BaseModel):
    shareUrl: str
    targetCid: Optional[str] = None
    targetDir: Optional[str] = None
    confirm: bool = False


class QRCookieExchangePayload(BaseModel):
    """One-time QR exchange ticket; the Cookie never crosses this boundary."""

    name: Optional[str] = None
    driveId: Optional[str] = None
    app: Optional[str] = None
    uid: Optional[str] = None
    time: Optional[int] = None
    sign: Optional[str] = None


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


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    def find_drive(drive_id: str) -> Optional[Dict[str, Any]]:
        return next(
            (item for item in services.db_cloud_repo.fetch_all() if item["id"] == drive_id),
            None,
        )

    def capability_row(drive_id: str) -> Optional[Dict[str, Any]]:
        row = services.db_conn.execute(
            "SELECT * FROM pan115_capability_probe WHERE drive_id = ?", (drive_id,)
        ).fetchone()
        return dict(row) if row else None

    def capability_response(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not row:
            return {
                "credentialValid": None,
                "loginApp": "web",
                "capabilities": {
                    "account": "unknown", "files": "unknown", "folders": "unknown",
                    "receiveHistory": "unknown", "shareReceive": "unknown",
                },
                "checkedAt": None,
            }
        return {
            "credentialValid": (
                True if row.get("account_state") == "ok"
                else False if row.get("account_state") == "invalid"
                else None
            ),
            "loginApp": row.get("login_app") or "web",
            "credentialSource": row.get("credential_source"),
            "userAgentConfigured": bool(row.get("user_agent_configured")),
            "capabilities": {
                "account": row.get("account_state") or "unknown",
                "files": row.get("files_state") or "unknown",
                "folders": row.get("folders_state") or "unknown",
                "receiveHistory": row.get("receive_history_state") or "unknown",
                "shareReceive": row.get("share_receive_state") or "unknown",
            },
            "lastErrorCode": row.get("last_error_code"),
            "checkedAt": row.get("checked_at"),
            "nextCheckAt": row.get("next_check_at"),
        }

    def reset_capability_probe(drive_id: str, configs: Dict[str, Any]) -> None:
        """Clear probe results after a credential or client changes."""
        with services.db_conn:
            services.db_conn.execute(
                """INSERT INTO pan115_capability_probe
                   (drive_id, login_app, credential_source, user_agent_configured,
                    account_state, files_state, folders_state, receive_history_state,
                    share_receive_state, checked_at, last_error_code, updated_at)
                   VALUES (?, ?, ?, ?, 'unknown', 'unknown', 'unknown', 'unknown', 'unknown', NULL, NULL, datetime('now'))
                   ON CONFLICT(drive_id) DO UPDATE SET
                     login_app = excluded.login_app,
                     credential_source = excluded.credential_source,
                     user_agent_configured = excluded.user_agent_configured,
                     account_state = 'unknown', files_state = 'unknown', folders_state = 'unknown',
                     receive_history_state = 'unknown', share_receive_state = 'unknown',
                     checked_at = NULL, last_error_code = NULL, updated_at = excluded.updated_at""",
                (drive_id, configs.get("loginApp", "web"), configs.get("credentialSource"),
                 int(bool(configs.get("userAgent")))),
            )

    def save_capability_probe(drive: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
        capabilities = result.get("capabilities") or {}
        account_state = capabilities.get("account", "unknown")
        now = result.get("checkedAt") or datetime.now(timezone.utc).isoformat()
        with services.db_conn:
            services.db_conn.execute(
                """INSERT INTO pan115_capability_probe
                   (drive_id, login_app, credential_source, user_agent_configured,
                    account_state, files_state, folders_state, receive_history_state,
                    share_receive_state, last_error_code, checked_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(drive_id) DO UPDATE SET
                     login_app = excluded.login_app, credential_source = excluded.credential_source,
                     user_agent_configured = excluded.user_agent_configured,
                     account_state = excluded.account_state, files_state = excluded.files_state,
                     folders_state = excluded.folders_state, receive_history_state = excluded.receive_history_state,
                     share_receive_state = excluded.share_receive_state, last_error_code = excluded.last_error_code,
                     checked_at = excluded.checked_at, updated_at = excluded.updated_at""",
                (drive["id"], result.get("loginApp", "web"), drive["configs"].get("credentialSource"),
                 int(bool(drive["configs"].get("userAgent"))), account_state,
                 capabilities.get("files", "unknown"), capabilities.get("folders", "unknown"),
                 capabilities.get("receiveHistory", "unknown"), capabilities.get("shareReceive", "unknown"),
                 result.get("lastErrorCode"), now, now),
            )
        result["checkedAt"] = now
        return result

    @router.get("/drives")
    async def drives():
        result = []
        for drive in services.db_cloud_repo.fetch_all():
            configs = drive.pop("configs", {})
            item = to_camel(drive)
            item["cookieConfigured"] = bool(configs.get("cookie"))
            item["tokenConfigured"] = bool(configs.get("token") or configs.get("access_token") or configs.get("authorization"))
            if drive.get("kind") == "pan115":
                probe = capability_response(capability_row(drive["id"]))
                item.update({
                    "credentialValid": probe.get("credentialValid"),
                    "loginApp": configs.get("loginApp") or probe.get("loginApp") or "web",
                    "credentialSource": configs.get("credentialSource") or probe.get("credentialSource"),
                    "userAgentConfigured": bool(configs.get("userAgent")),
                    "capabilities": probe.get("capabilities"),
                    "capabilityCheckedAt": probe.get("checkedAt"),
                    "capabilityErrorCode": probe.get("lastErrorCode"),
                })
            result.append(item)
        return result

    @router.post("/drives")
    async def add_drive(payload: DriveCreate):
        drive_id = str(uuid.uuid4())
        if payload.kind == "pan115":
            configs = dict(payload.pan115 or {})
            if configs.get("cookie"):
                raise HTTPException(400, "115 Cookie 必须通过扫码登录获取")
            raise HTTPException(400, "请使用扫码登录添加 115 云盘")
        elif payload.kind == "openlist":
            configs = payload.openlist or {}
            client = OpenListClient(drive_id, payload.name, configs, services.http_proxy)
        else:
            raise HTTPException(400, "不支持的云盘类型")
        if not await client.ping(): raise HTTPException(400, "云盘连接或凭证验证失败")
        services.db_cloud_repo.add({"id": drive_id, "name": payload.name, "kind": payload.kind, "configs": configs, "is_default": True})
        with services.db_conn:
            services.db_conn.execute(
                "INSERT OR IGNORE INTO pan115_capability_probe(drive_id, login_app, credential_source, user_agent_configured, updated_at) VALUES (?, ?, ?, ?, datetime('now'))",
                (drive_id, configs.get("loginApp", "web"), configs.get("credentialSource"), int(bool(configs.get("userAgent")))),
            )
        return {"id": drive_id, "name": payload.name, "kind": payload.kind, "isDefault": True, "cookieConfigured": bool(configs.get("cookie")), "tokenConfigured": bool(configs.get("token")), "loginApp": configs.get("loginApp", "web")}

    @router.put("/drives/{drive_id}")
    async def update_drive(drive_id: str, payload: DriveUpdate):
        drive = next((item for item in services.db_cloud_repo.fetch_all() if item["id"] == drive_id), None)
        if not drive: raise HTTPException(404, "云盘不存在")
        if payload.cookie is not None:
            raise HTTPException(400, "115 Cookie 必须通过扫码登录获取")
        configs = dict(drive["configs"])
        if payload.clearCookie:
            configs.pop("cookie", None)
        if payload.loginApp is not None:
            try:
                configs["loginApp"] = Pan115QRLogin.normalize_app(payload.loginApp)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if payload.credentialSource is not None:
            configs["credentialSource"] = payload.credentialSource.strip()[:32] or "manual"
        if payload.clearUserAgent:
            configs.pop("userAgent", None)
        elif payload.userAgent is not None:
            configs["userAgent"] = payload.userAgent.strip()[:256]
        drive["name"] = payload.name or drive["name"]; drive["configs"] = configs
        services.db_cloud_repo.add(drive)
        if payload.clearCookie:
            with services.db_conn:
                services.db_conn.execute(
                    "DELETE FROM cloud_drive_config WHERE drive_id = ? AND key = 'cookie'",
                    (drive_id,),
                )
        reset_capability_probe(drive_id, configs)
        await Pan115GuardRegistry.reset(drive_id)
        return {"status": "ok", "cookieConfigured": bool(configs.get("cookie")), "loginApp": configs.get("loginApp", "web")}

    @router.delete("/drives/{drive_id}")
    async def delete_drive(drive_id: str):
        services.db_cloud_repo.delete(drive_id); await Pan115GuardRegistry.reset(drive_id)
        return {"status": "ok"}

    @router.post("/drives/{drive_id}/test")
    async def test_drive(drive_id: str):
        drive = find_drive(drive_id)
        if not drive: raise HTTPException(404, "云盘不存在")
        if drive.get("kind") == "pan115":
            result = await Pan115Client(
                drive["id"], drive["name"], drive["configs"], services.http_proxy
            ).probe_capabilities()
            result = save_capability_probe(drive, result)
            valid = result.get("credentialValid")
            capabilities = result.get("capabilities") or {}
            # 账号有效不等于业务链路完整可用。 只有账号、文件、目录和
            # 接收记录都明确可用时，"测试账号" 才能返回连接正常；否则
            # 前端必须显示为接口不可用或待检查，避免误导用户继续转存。
            required_capabilities = ("account", "files", "folders", "receiveHistory")
            all_capabilities_ok = all(
                capabilities.get(name) == "ok" for name in required_capabilities
            )
            return {
                "ok": valid is True and all_capabilities_ok,
                "credentialValid": valid,
                "capabilities": capabilities,
                "checkedAt": result.get("checkedAt"),
                "lastErrorCode": result.get("lastErrorCode"),
                "loginApp": drive["configs"].get("loginApp", "web"),
            }
        client = make_drive_client(drive, drive["configs"], services.http_proxy)
        ok = await client.ping()
        return {"ok": ok, "credentialValid": ok, "loginApp": drive["configs"].get("loginApp", "web")}

    @router.post("/drives/{drive_id}/capabilities/check")
    async def check_capabilities(drive_id: str):
        drive = find_drive(drive_id)
        if not drive or drive.get("kind") != "pan115":
            raise HTTPException(404, "115 云盘不存在")
        result = await Pan115Client(
            drive["id"], drive["name"], drive["configs"], services.http_proxy
        ).probe_capabilities()
        result = save_capability_probe(drive, result)
        return result

    @router.post("/drives/{drive_id}/transfer-test")
    async def transfer_test(drive_id: str, payload: TransferTestPayload):
        drive = find_drive(drive_id)
        if not drive or drive.get("kind") != "pan115":
            raise HTTPException(404, "115 云盘不存在")
        if not payload.confirm:
            # This submits a real task against the user's 115 account. The
            # console asks before calling, but the safeguard belongs with the
            # action rather than only in the UI.
            raise HTTPException(400, "真实转存测试需要明确确认")
        if not payload.shareUrl.strip():
            raise HTTPException(400, "请提供 115 分享、ed2k 或 magnet 链接")
        if not payload.targetCid and not payload.targetDir:
            raise HTTPException(400, "请提供目标目录")
        client = Pan115Client(drive["id"], drive["name"], drive["configs"], services.http_proxy)
        try:
            cid = payload.targetCid.strip() if payload.targetCid else await client.get_dir_id(payload.targetDir or "")
            share_url = payload.shareUrl.strip()
            transfer_type = transfer_type_for_url(share_url)
            is_115 = is_115_share(share_url, allow_code115=True)
            if transfer_type in {"ed2k", "magnet"}:
                result = await client.offload(
                    share_url, payload.targetDir or "", target_cid=cid if payload.targetCid else None,
                )
            else:
                if not is_115:
                    raise HTTPException(400, "请提供 115 分享、ed2k 或 magnet 链接")
                share_code, receive_code = client._share_credentials(share_url)
                if not share_code:
                    raise HTTPException(400, "无法识别 115 分享链接")
                api_base = client._share_api_base(share_url)
                file_ids = await client._share_file_ids(
                    share_code, receive_code, api_base=api_base
                )
                result = await client.share_receive(
                    share_code, receive_code, cid, file_ids=file_ids,
                    api_base=api_base,
                )
        except HTTPException:
            raise
        except Pan115CredentialError as exc:
            raise HTTPException(401, "115 Cookie 已失效") from exc
        except Pan115AccessCodeError as exc:
            raise HTTPException(400, "115 分享访问码无效") from exc
        except Pan115ShareInvalidError as exc:
            raise HTTPException(409, "115 分享已明确失效") from exc
        except Pan115ShareReceiveRejectedError as exc:
            return {
                "ok": False,
                "transferState": "rejected",
                "providerState": "rejected",
                "providerCode": exc.provider_code,
                "providerMessage": str(exc)[:240],
                "canResubmit": True,
            }
        except Pan115ShareUncertainError as exc:
            return {
                "ok": False,
                "transferState": "unconfirmed",
                "providerState": "unknown",
                "providerMessage": str(exc)[:240] or "115 未返回可确认的转存状态",
                "canResubmit": True,
            }
        except Pan115CircuitOpenError as exc:
            raise HTTPException(
                status_code=503,
                detail="115 请求暂时暂停",
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        except Exception as exc:
            logger.warning("115 transfer test failed: %s", type(exc).__name__)
            raise HTTPException(400, "115 转存测试失败，请查看能力状态") from exc
        state = result.get("state") or result.get("provider_state") or "unknown"
        transfer_type = transfer_type_for_url(payload.shareUrl)
        effective_state = "pending" if state == "duplicate" and result.get("providerReceiveId") else state
        return {
            "ok": effective_state in {"pending", "completed"},
            "transferType": transfer_type,
            "transferLabel": transfer_label(transfer_type),
            "transferState": "completed" if effective_state == "completed" else "processing" if effective_state == "pending" else "unconfirmed",
            "providerState": state,
            "providerCode": result.get("providerCode") or result.get("provider_code"),
            "providerReceiveId": result.get("providerReceiveId") or result.get("provider_receive_id"),
            "providerProgress": result.get("providerProgress") or result.get("provider_progress"),
            "providerMessage": result.get("providerMessage") or result.get("provider_message"),
            "targetCid": cid,
            "canResubmit": state in {"unknown", "duplicate"} and not (result.get("providerReceiveId") or result.get("provider_receive_id")),
        }

    @router.get("/drives/115/risk-status")
    async def risk_status():
        stored = [to_camel(dict(row)) for row in services.db_conn.execute("SELECT * FROM pan115_runtime_state ORDER BY drive_id").fetchall()]
        live = {item["driveId"]: item for item in Pan115GuardRegistry.statuses()}
        return [live.get(item["driveId"], item) for item in stored]

    @router.get("/drives/115/folders")
    async def folders(cid: str = "0", drive_id: Optional[str] = None):
        drives = [item for item in services.db_cloud_repo.fetch_all() if item["kind"] == "pan115"]
        default_drive = next((item for item in drives if item.get("is_default")), None)
        if drive_id and (not default_drive or drive_id != default_drive["id"]):
            raise HTTPException(400, "只能浏览默认 115 云盘")
        drive = default_drive
        if not drive: raise HTTPException(400, "未配置 115 云盘")
        result = await Pan115Client(
            drive["id"], drive["name"], drive["configs"], services.http_proxy
        ).folders(cid)
        result["driveId"] = drive["id"]
        result["driveName"] = drive["name"]
        return result

    @router.get("/drives/115/qrcode/token")
    async def qr_token(app: str = "web"):
        try:
            app = Pan115QRLogin.normalize_app(app)
            return await Pan115QRLogin.get_token(app, services.http_proxy)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            logger.error("115 QR token request failed: %s", exc)
            raise HTTPException(500, "获取 115 扫码 Token 失败") from exc

    @router.get("/drives/115/qrcode/status")
    async def qr_status(uid: str, time: int, sign: str, app: str = "web"):
        try:
            app = Pan115QRLogin.normalize_app(app)
            return await Pan115QRLogin.poll_status_only(uid, time, sign, app, services.http_proxy)
        except Pan115QRLogin.ResponseError as exc:
            raise HTTPException(502, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            logger.error("115 QR status request failed: %s", exc)
            raise HTTPException(502, "115 扫码状态接口暂不可用，请重新生成二维码") from exc

    @router.get("/drives/115/qrcode/image")
    async def qr_image(uid: str, app: str = "web"):
        """Return the short-lived QR bitmap through the authenticated API origin."""
        try:
            selected_app = Pan115QRLogin.normalize_app(app)
            image = await Pan115QRLogin.get_qr_image(uid, selected_app, services.http_proxy)
            content_type = (image.headers.get("content-type") or "").split(";", 1)[0].lower()
            if image.status_code != 200 or content_type not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
                raise Pan115QRLogin.ResponseError("115 二维码图片暂不可用，请重新生成")
            return Response(
                content=image.content,
                media_type=content_type,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        except Pan115QRLogin.ResponseError as exc:
            raise HTTPException(502, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            logger.error("115 QR image request failed: %s", type(exc).__name__)
            raise HTTPException(502, "获取 115 二维码图片失败，请重新生成") from exc

    @router.post("/drives/115/qrcode/cookie")
    async def qr_cookie(
        payload: Optional[QRCookieExchangePayload] = Body(default=None),
        uid: Optional[str] = None,
        time: Optional[int] = None,
        sign: Optional[str] = None,
        app: str = "web",
    ):
        """Exchange a confirmed QR ticket and persist the Cookie server-side."""
        values = payload or QRCookieExchangePayload(
            uid=uid, time=time, sign=sign, app=app,
        )
        selected_app = values.app or app
        try:
            selected_app = Pan115QRLogin.normalize_app(selected_app)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not values.uid or values.time is None or not values.sign:
            raise HTTPException(400, "扫码凭证不完整，请重新生成二维码")

        try:
            exchanged = await Pan115QRLogin.exchange_cookie(
                values.uid, values.time, values.sign, selected_app, services.http_proxy
            )
            cookie = str(exchanged.get("cookie") or "").strip()
            if not cookie:
                raise ValueError("empty_cookie")
        except Pan115QRLogin.ResponseError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            if str(exc) == "empty_cookie":
                logger.error("115 QR cookie exchange returned no credential")
                raise HTTPException(502, "115 扫码未返回有效凭证") from exc
            raise HTTPException(400, "扫码凭证无效，请重新生成二维码") from exc
        except Exception as exc:
            logger.error("115 QR cookie exchange failed: %s", type(exc).__name__)
            raise HTTPException(500, "115 扫码换取 Cookie 失败") from exc

        drive_id = values.driveId or str(uuid.uuid4())
        existing = find_drive(values.driveId) if values.driveId else None
        if values.driveId and (not existing or existing.get("kind") != "pan115"):
            raise HTTPException(404, "115 云盘不存在")
        name = (values.name or (existing or {}).get("name") or "115 网盘").strip()[:80] or "115 网盘"
        configs = dict((existing or {}).get("configs") or {})
        configs.update({"cookie": cookie, "loginApp": selected_app, "credentialSource": "qr"})
        services.db_cloud_repo.add({
            "id": drive_id,
            "name": name,
            "kind": "pan115",
            "configs": configs,
            "is_default": bool((existing or {}).get("is_default", True)),
        })
        reset_capability_probe(drive_id, configs)
        await Pan115GuardRegistry.reset(drive_id)
        return {
            "status": "success",
            "drive": {
                "id": drive_id,
                "name": name,
                "kind": "pan115",
                "cookieConfigured": True,
                "loginApp": selected_app,
                "credentialSource": "qr",
            },
            "message": "115 Cookie 已通过扫码更新" if existing else "115 账号已通过扫码添加",
        }

    @router.get("/servers")
    async def servers():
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
    async def delete_server(server_id: str):
        services.db_media_repo.delete(server_id); services.reload_config(); return {"status": "ok"}

    @router.get("/servers/{server_id}/libraries")
    async def server_libraries(server_id: str):
        server = next((item for item in services.db_media_repo.fetch_all() if item["id"] == server_id), None)
        if not server: raise HTTPException(404, "媒体服务器不存在")
        return [item.to_dict() for item in await services.pipeline.library_sync.client_for(server).libraries()]

    @router.get("/library-mappings")
    async def mappings(): return to_camel(services.pipeline.snapshots.mappings())

    @router.put("/library-mappings/{category}")
    async def save_mapping(category: str, payload: MappingUpdate):
        if category not in {"电影", "剧集", "动漫", "综艺"}: raise HTTPException(400, "分类无效")
        services.pipeline.snapshots.upsert_mapping({"server_id": payload.serverId, "category": category, "library_id": payload.libraryId, "library_name": payload.libraryName, "local_root": services.config.localMediaRoot})
        return {"status": "ok"}

    @router.delete("/library-mappings/{category}")
    async def delete_mapping(category: str, serverId: str):
        if category not in {"电影", "剧集", "动漫", "综艺"}:
            raise HTTPException(400, "分类无效")
        with services.db_conn:
            services.db_conn.execute(
                "DELETE FROM media_library_mapping WHERE server_id = ? AND category = ?",
                (serverId, category),
            )
        return {"status": "ok"}

    return router

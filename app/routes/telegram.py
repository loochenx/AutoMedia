from typing import Any, Optional

import io

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from app.api_utils import redacted_http_error, to_camel
from app.contracts.api_console import (
    AsyncJobAccepted,
    StatusResult,
    TelegramAccountState,
    TelegramChannelItem,
    TelegramChannelPreview,
    TelegramChannelSaveResult,
    TelegramStatsResponse,
    TelegramTaskStatus,
)


class ChannelInput(BaseModel):
    raw: str
    category: Optional[str] = None
    trustScore: int = 50


class ChannelUpdate(BaseModel):
    category: Optional[str] = None
    trustScore: Optional[int] = None
    enabled: Optional[bool] = None


class SyncRequest(BaseModel):
    channelId: str
    mode: str = "incremental"


class TwoFactorRequest(BaseModel):
    password: str


class IndexClearRequest(BaseModel):
    channelId: Optional[str] = None


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/telegram")

    @router.get("/account", response_model=TelegramAccountState, response_model_exclude_unset=True)
    async def account():
        return services.telegram_source.account_state()

    @router.post("/auth/qr", response_model=TelegramAccountState, response_model_exclude_unset=True)
    async def start_qr():
        try:
            return await services.telegram_source.start_qr()
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None
        except RuntimeError as exc:
            raise redacted_http_error(502, exc) from None

    @router.get("/auth/qr/status", response_model=TelegramAccountState, response_model_exclude_unset=True)
    async def qr_status():
        return services.telegram_source.account_state()

    @router.get("/auth/qr/image")
    async def qr_image():
        qr = services.telegram_source._qr
        if not qr or services.telegram_source.account_state()["status"] != "pending":
            raise HTTPException(404, "二维码不存在或已过期")
        try:
            import qrcode
            image = qrcode.make(qr.url)
            output = io.BytesIO()
            image.save(output, format="PNG")
            return Response(
                output.getvalue(), media_type="image/png",
                headers={"Cache-Control": "no-store"},
            )
        except ImportError:
            raise HTTPException(503, "二维码组件未安装") from None

    @router.post("/auth/2fa", response_model=TelegramAccountState, response_model_exclude_unset=True)
    async def submit_2fa(payload: TwoFactorRequest):
        try:
            return await services.telegram_source.submit_2fa(payload.password)
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.post("/auth/logout", response_model=StatusResult, response_model_exclude_unset=True)
    async def logout():
        await services.telegram_source.logout()
        return {"status": "ok"}

    @router.post("/channels/preview", response_model=list[TelegramChannelPreview], response_model_exclude_unset=True)
    async def preview(payload: ChannelInput):
        try:
            return await services.telegram_source.preview_channels(payload.raw)
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.post("/channels", response_model=TelegramChannelSaveResult, response_model_exclude_unset=True)
    async def add_channels(payload: ChannelInput):
        try:
            previews = await services.telegram_source.preview_channels(payload.raw)
            count = services.telegram_source.upsert_channels(
                previews, payload.category, payload.trustScore
            )
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None
        if not count:
            raise HTTPException(409, "没有可保存的频道，请先在官方 Telegram 客户端加入")
        return {"status": "ok", "saved": count, "channels": to_camel(services.telegram_source.channels())}

    @router.get("/channels", response_model=list[TelegramChannelItem], response_model_exclude_unset=True)
    async def channels():
        return to_camel(services.telegram_source.channels())

    @router.patch("/channels/{channel_id}", response_model=StatusResult, response_model_exclude_unset=True)
    async def update_channel(channel_id: str, payload: ChannelUpdate):
        row = services.db_conn.execute(
            "SELECT id FROM telegram_channel WHERE id = ? OR channel_id = ?",
            (channel_id, channel_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "频道不存在")
        values = payload.model_dump(exclude_unset=True)
        mapping = {"trustScore": "trust_score"}
        allowed = {"category", "trustScore", "enabled"}
        with services.db_conn:
            for key, value in values.items():
                if key not in allowed:
                    continue
                if key == "trustScore" and value is None:
                    raise HTTPException(422, "可信度不能为空")
                if key == "trustScore":
                    value = max(0, min(int(value), 100))
                if key == "enabled":
                    value = int(bool(value))
                services.db_conn.execute(
                    f"UPDATE telegram_channel SET {mapping.get(key, key)} = ?, updated_at = datetime('now') WHERE id = ?",
                    (value, row["id"]),
                )
        return {"status": "ok"}

    @router.delete("/channels/{channel_id}", response_model=StatusResult, response_model_exclude_unset=True)
    async def delete_channel(channel_id: str):
        row = services.db_conn.execute(
            "SELECT id FROM telegram_channel WHERE id = ? OR channel_id = ?",
            (channel_id, channel_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "频道不存在")
        with services.db_conn:
            services.db_conn.execute(
                "DELETE FROM telegram_channel WHERE id = ?", (row["id"],)
            )
        return {"status": "ok"}

    @router.post("/sync", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def sync(payload: SyncRequest, response: Response):
        if payload.mode not in {"incremental", "backfill", "recent_full"}:
            raise HTTPException(400, "同步模式无效")
        try:
            response.status_code = 202
            return services.api_jobs.enqueue_telegram_sync(
                payload.channelId, payload.mode, "manual"
            )
        except KeyError:
            raise HTTPException(404, "频道不存在") from None

    @router.post("/index/recent", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def index_recent(response: Response):
        response.status_code = 202
        return services.api_jobs.enqueue_telegram_recent_index("manual")

    @router.get("/index/status", response_model=TelegramTaskStatus, response_model_exclude_unset=True)
    async def recent_index_status():
        return services.telegram_source.recent_index_status()

    @router.post("/access-codes/backfill", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def backfill_access_codes(response: Response):
        """Re-read only existing Telegram origins missing an access code."""
        response.status_code = 202
        return services.api_jobs.enqueue_telegram_access_code_backfill("manual")

    @router.get("/access-codes/status", response_model=TelegramTaskStatus, response_model_exclude_unset=True)
    async def access_codes_status():
        return services.telegram_source.access_code_backfill_status()

    @router.post("/access-codes/reconcile", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def reconcile_access_codes(response: Response):
        response.status_code = 202
        return services.api_jobs.enqueue_telegram_access_code_reconcile("manual")

    @router.get("/access-codes/reconcile/status", response_model=TelegramTaskStatus, response_model_exclude_unset=True)
    async def reconcile_access_codes_status():
        return services.telegram_source.access_code_reconcile_status()

    @router.get("/stats", response_model=TelegramStatsResponse, response_model_exclude_unset=True)
    async def stats():
        return {
            **services.telegram_source.account_state(),
            **services.telegram_source.stats(),
        }

    @router.post("/index/clear", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def clear_index(payload: IndexClearRequest, response: Response):
        try:
            response.status_code = 202
            return services.api_jobs.enqueue_index_clear(
                payload.channelId, "manual"
            )
        except KeyError:
            raise HTTPException(404, "频道不存在") from None

    return router

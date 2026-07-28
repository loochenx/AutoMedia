import logging
from typing import Optional

import httpx

from app.config import CredentialStore


logger = logging.getLogger("notify")


class NotifyRouter:
    """Telegram Bot-only notification service for completed media ingestion."""

    def __init__(self, proxy: Optional[str] = None):
        self.proxy = proxy

    def _httpx_client(self) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=2, max_connections=4)
        options = {"limits": limits, "timeout": 10.0}
        if self.proxy and self.proxy.strip():
            options["proxy"] = self.proxy.strip()
        return httpx.AsyncClient(**options)

    async def send(
        self, title: str, body: str, channel_id: Optional[str] = None
    ) -> None:
        token = CredentialStore.get("telegram.bot.token")
        chat_id = (
            CredentialStore.get(f"telegram.bot.chat.{channel_id}")
            if channel_id else None
        ) or CredentialStore.get("telegram.bot.chat.default")
        if not token or not chat_id:
            logger.info("Telegram Bot 入库通知未配置，已跳过")
            return
        try:
            async with self._httpx_client() as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"🔔 *{title}*\n\n{body}",
                        "parse_mode": "Markdown",
                    },
                )
                response.raise_for_status()
            logger.info("Telegram Bot 入库通知发送成功")
        except Exception:
            logger.exception("Telegram Bot 入库通知发送失败")

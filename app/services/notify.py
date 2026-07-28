import httpx
import logging
import json
from typing import Optional, Dict, Any, List
from app.config import CredentialStore
from app.db import NotifyChannelRepo

logger = logging.getLogger("notify")

class NotifyRouter:
    def __init__(self, proxy: Optional[str] = None, notify_repo: Optional[NotifyChannelRepo] = None):
        self.proxy = proxy
        self.notify_repo = notify_repo

    def _httpx_client(self) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
        if self.proxy and self.proxy.strip():
            return httpx.AsyncClient(proxy=self.proxy.strip(), limits=limits, timeout=10.0)
        return httpx.AsyncClient(limits=limits, timeout=10.0)

    async def send(self, title: str, body: str, channel_id: Optional[str] = None):
        """Send notification across active channels or fallback to Telegram credential store"""
        channels = []
        if self.notify_repo:
            try:
                channels = self.notify_repo.fetch_all()
            except Exception as e:
                logger.error(f"Failed to fetch notify channels: {e}")

        active_channels = [c for c in channels if c.get("enabled")]
        if channel_id:
            active_channels = [c for c in active_channels if c.get("id") == channel_id]

        if active_channels:
            for ch in active_channels:
                await self._send_to_channel(ch, title, body)
            return

        # Fallback to Telegram CredentialStore config
        await self._send_telegram_fallback(title, body, channel_id)

    async def _send_to_channel(self, channel: Dict[str, Any], title: str, body: str):
        kind = (channel.get("kind") or "").lower()
        config = channel.get("config") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except Exception:
                config = {}

        try:
            async with self._httpx_client() as client:
                if kind == "telegram":
                    token = config.get("token") or CredentialStore.get("telegram.bot.token")
                    chat_id = config.get("chatId") or config.get("chat_id") or CredentialStore.get("telegram.bot.chat.default")
                    if token and chat_id:
                        url = f"https://api.telegram.org/bot{token}/sendMessage"
                        await client.post(url, json={"chat_id": chat_id, "text": f"🔔 *{title}*\n\n{body}", "parse_mode": "Markdown"})
                elif kind == "wxpusher":
                    app_token = config.get("appToken")
                    uids = config.get("uids") or []
                    if isinstance(uids, str):
                        uids = [u.strip() for u in uids.split(",") if u.strip()]
                    if app_token and uids:
                        url = "https://wxpusher.zjyble.com/api/send/message"
                        payload = {"appToken": app_token, "content": f"### {title}\n\n{body}", "contentType": 3, "uids": uids}
                        await client.post(url, json=payload)
                elif kind in ("serverchan", "server_chan", "sct"):
                    send_key = config.get("sendKey") or config.get("send_key")
                    if send_key:
                        url = f"https://sctapi.ftqq.com/{send_key}.send"
                        await client.post(url, data={"title": title, "desp": body})
                elif kind == "bark":
                    server = (config.get("server") or "https://api.day.app").rstrip("/")
                    device_key = config.get("deviceKey") or config.get("device_key")
                    if device_key:
                        url = f"{server}/{device_key}/{title}/{body}"
                        await client.get(url)
                elif kind == "pushplus":
                    token = config.get("token")
                    if token:
                        url = "http://www.pushplus.plus/send"
                        await client.post(url, json={"token": token, "title": title, "content": body, "template": "markdown"})
                elif kind == "webhook":
                    webhook_url = config.get("url")
                    if webhook_url:
                        await client.post(webhook_url, json={"title": title, "body": body, "message": f"{title}\n{body}"})
                logger.info(f"Notification sent to channel '{channel.get('name')}' ({kind})")
        except Exception as e:
            logger.error(f"Failed to send notification via channel '{channel.get('name')}': {e}")

    async def _send_telegram_fallback(self, title: str, body: str, channel_id: Optional[str] = None):
        token = CredentialStore.get("telegram.bot.token")
        if not token:
            logger.warning(f"[Notify STUB] {title}: {body} (telegram.bot.token not configured)")
            return

        chat = None
        if channel_id:
            chat = CredentialStore.get(f"telegram.bot.chat.{channel_id}")
        if not chat:
            chat = CredentialStore.get("telegram.bot.chat.default")

        if not chat:
            logger.warning(f"[Notify STUB] {title}: {body} (telegram.bot.chat.default not configured)")
            return

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat,
            "text": f"🔔 *{title}*\n\n{body}",
            "parse_mode": "Markdown"
        }

        try:
            async with self._httpx_client() as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                logger.info(f"Fallback notification sent successfully to Telegram chat {chat}")
        except Exception as e:
            logger.error(f"Failed to send Telegram fallback notification: {e}")

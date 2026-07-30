import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import unquote, urlsplit

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - the production image installs it.
    Fernet = None
    InvalidToken = ValueError

from app.config import AppConfig, AppPaths, CredentialStore
from app.domain import resource_share_hash
from app.pipeline_store import iso, utcnow
from app.resource_catalog import ResourceCatalog

try:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError, SessionPasswordNeededError
    from telethon.sessions import StringSession
    from telethon.tl.functions.messages import CheckChatInviteRequest
    from telethon.tl.types import ChatInviteAlready, PeerChannel
except ImportError:  # pragma: no cover
    TelegramClient = None
    FloodWaitError = SessionPasswordNeededError = RuntimeError
    StringSession = CheckChatInviteRequest = ChatInviteAlready = PeerChannel = None


logger = logging.getLogger("telegram.source")
TG_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>'\"]+|"
    r"tg://resolve\?[^\s<>'\"]+|^-100\d+$|^@\w+$",
    re.I,
)
SHARE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115p\.com|"
    r"115cdn\.cn|anxia\.com)/s/[A-Za-z0-9_-]+(?:\?[^\s<>'\"]*)?|code115://[A-Za-z0-9_-]+",
    re.I,
)
HOSTED_115_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115p\.com|"
    r"115cdn\.cn|anxia\.com)(?:/[^\s<>'\"]*)?",
    re.I,
)
ACCESS_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|password)\s*[:：=]?\s*([A-Za-z0-9]{4,12})",
    re.I,
)
RECENT_INDEX_BATCH_SIZE = 100
RECENT_INDEX_PAGE_DELAY_SECONDS = 2
CHANNEL_ENTITY_CACHE_SECONDS = 600


@dataclass(frozen=True)
class TelegramLinkExtraction:
    """Safe, in-memory classification of one Telegram message's links."""

    share_urls: List[str]
    body_count: int = 0
    entity_count: int = 0
    button_count: int = 0
    unresolved_115_count: int = 0


def _safe_mode(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


class EncryptedTelegramSession:
    def __init__(self, key_path: Path = AppPaths.TELEGRAM_SESSION_KEY,
                 session_path: Path = AppPaths.TELEGRAM_SESSION):
        self.key_path = key_path
        self.session_path = session_path

    def _fernet(self) -> Fernet:
        if Fernet is None:
            raise RuntimeError("Telegram 加密依赖未安装")
        if not self.key_path.exists():
            self.key_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, Fernet.generate_key())
                os.fsync(fd)
            finally:
                os.close(fd)
        _safe_mode(self.key_path, 0o600)
        return Fernet(self.key_path.read_bytes().strip())

    def load(self) -> str:
        if not self.session_path.exists():
            return ""
        _safe_mode(self.session_path, 0o600)
        try:
            return self._fernet().decrypt(self.session_path.read_bytes()).decode("utf-8")
        except (InvalidToken, ValueError):
            logger.error("Encrypted Telegram session could not be decrypted")
            return ""

    def save(self, value: str) -> None:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._fernet().encrypt(value.encode("utf-8"))
        temp = self.session_path.with_name(f".{self.session_path.name}.{uuid.uuid4().hex}")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, self.session_path)
        _safe_mode(self.session_path, 0o600)

    def clear(self) -> None:
        if self.session_path.exists():
            self.session_path.unlink()


class TelegramSourceService:
    def __init__(self, conn: sqlite3.Connection, catalog: ResourceCatalog):
        self.conn = conn
        self.catalog = catalog
        self.sessions = EncryptedTelegramSession()
        self.client: Any = None
        self._qr: Any = None
        self._qr_waiter: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._channel_entities: Dict[str, tuple[float, Any]] = {}

    def _credentials(self) -> tuple[int, str]:
        raw_id = (CredentialStore.get("telegram.user.api_id") or "").strip()
        api_hash = (CredentialStore.get("telegram.user.api_hash") or "").strip()
        if not raw_id or not api_hash:
            raise ValueError("Telegram API 凭证未配置")
        return int(raw_id), api_hash

    def configured(self) -> bool:
        try:
            self._credentials()
            return True
        except (ValueError, TypeError):
            return False

    def account_state(self) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM telegram_account_state WHERE id = 1"
        ).fetchone()
        state = dict(row) if row else {"status": "logged_out"}
        return {
            "configured": self.configured(),
            "status": state.get("status") or "logged_out",
            "displayName": state.get("display_name"),
            "username": state.get("username"),
            "qrExpiresAt": state.get("qr_expires_at"),
            "floodWaitUntil": state.get("flood_wait_until"),
            "lastErrorCode": state.get("last_error_code"),
            "updatedAt": state.get("updated_at"),
        }

    def _save_state(self, **values: Any) -> None:
        values["updated_at"] = iso()
        columns = {"id": 1, **values}
        names = ", ".join(columns)
        slots = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{key}=excluded.{key}" for key in columns if key != "id"
        )
        with self.conn:
            self.conn.execute(
                f"""INSERT INTO telegram_account_state ({names}) VALUES ({slots})
                    ON CONFLICT(id) DO UPDATE SET {updates}""",
                tuple(columns.values()),
            )

    async def _make_client(self) -> Any:
        if TelegramClient is None:
            raise RuntimeError("Telegram 依赖未安装")
        api_id, api_hash = self._credentials()
        client = TelegramClient(
            StringSession(self.sessions.load()), api_id, api_hash,
            device_model="MediaVault", app_version="3.2",
            system_version="Python", sequential_updates=True,
            proxy=self._proxy_from_url(AppConfig.load().httpProxy),
            timeout=8, connection_retries=1, retry_delay=1,
        )
        try:
            await asyncio.wait_for(client.connect(), timeout=15)
        except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
            with suppress(Exception):
                await client.disconnect()
            raise RuntimeError(
                "无法连接 Telegram，请检查系统设置中的代理地址"
            ) from exc
        return client

    @staticmethod
    def _proxy_from_url(raw_url: Optional[str]) -> Optional[Dict[str, Any]]:
        raw = (raw_url or "").strip()
        if not raw:
            return None
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        proxy_type = {
            "http": "http",
            "https": "http",
            "socks5": "socks5",
            "socks5h": "socks5",
            "socks4": "socks4",
            "socks4a": "socks4",
        }.get(scheme)
        if not proxy_type or not parsed.hostname or not parsed.port:
            raise ValueError("Telegram 代理地址格式无效")
        proxy: Dict[str, Any] = {
            "proxy_type": proxy_type,
            "addr": parsed.hostname,
            "port": parsed.port,
            "rdns": scheme in {"socks5h", "socks4a"},
        }
        if parsed.username:
            proxy["username"] = unquote(parsed.username)
        if parsed.password:
            proxy["password"] = unquote(parsed.password)
        return proxy

    async def restore(self) -> bool:
        if not self.configured() or not self.sessions.load():
            return False
        async with self._lock:
            if self.client and await self.client.is_user_authorized():
                return True
            client = await self._make_client()
            if not await client.is_user_authorized():
                await client.disconnect()
                self.sessions.clear()
                self._save_state(status="logged_out", last_error_code="session_invalid")
                return False
            self.client = client
            await self._persist_authorized(client)
            return True

    async def start_qr(self) -> Dict[str, Any]:
        async with self._lock:
            if self._qr_waiter:
                self._qr_waiter.cancel()
                self._qr_waiter = None
            if self.client:
                await self.client.disconnect()
                self.client = None
            self._qr = None
            self._save_state(
                status="connecting", qr_token_hash=None,
                qr_expires_at=None, last_error_code=None,
            )
            try:
                self.client = await self._make_client()
                if await self.client.is_user_authorized():
                    await self._persist_authorized(self.client)
                    return {"status": "completed", "expiresAt": None}
                self._qr = await asyncio.wait_for(
                    self.client.qr_login(), timeout=15
                )
            except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
                if self.client:
                    with suppress(Exception):
                        await self.client.disconnect()
                self.client = None
                self._save_state(
                    status="failed", last_error_code="connection_failed"
                )
                raise RuntimeError(
                    "无法连接 Telegram，请检查系统设置中的代理地址"
                ) from exc
            except RuntimeError as exc:
                if self.client:
                    with suppress(Exception):
                        await self.client.disconnect()
                self.client = None
                self._save_state(
                    status="failed", last_error_code="connection_failed"
                )
                if str(exc).startswith("无法连接 Telegram"):
                    raise
                logger.warning(
                    "Telegram connection initialization failed: %s",
                    type(exc).__name__,
                )
                raise RuntimeError("Telegram 登录初始化失败，请稍后重试") from None
            except Exception as exc:
                if self.client:
                    with suppress(Exception):
                        await self.client.disconnect()
                self.client = None
                self._save_state(
                    status="failed", last_error_code="qr_start_failed"
                )
                logger.warning(
                    "Telegram QR initialization failed: %s",
                    type(exc).__name__,
                )
                raise RuntimeError("Telegram 登录初始化失败，请稍后重试") from None
            expires = getattr(self._qr, "expires", None)
            expires_at = (
                expires.astimezone(timezone.utc).isoformat()
                if isinstance(expires, datetime)
                else iso(utcnow() + timedelta(minutes=2))
            )
            token_hash = hashlib.sha256(self._qr.url.encode("utf-8")).hexdigest()
            self._save_state(
                status="pending", qr_token_hash=token_hash,
                qr_expires_at=expires_at, last_error_code=None,
            )
            self._qr_waiter = asyncio.create_task(self._wait_for_qr(), name="telegram-qr")
            return {"status": "pending", "expiresAt": expires_at}

    async def _wait_for_qr(self) -> None:
        try:
            await self._qr.wait(timeout=130)
            await self._persist_authorized(self.client)
        except SessionPasswordNeededError:
            self._save_state(status="needs_2fa", last_error_code=None)
        except asyncio.TimeoutError:
            self._save_state(status="expired", last_error_code="qr_expired")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Telegram QR login failed")
            self._save_state(status="failed", last_error_code="qr_failed")

    async def submit_2fa(self, password: str) -> Dict[str, Any]:
        if not self.client:
            raise ValueError("扫码会话不存在或已过期")
        try:
            await self.client.sign_in(password=password)
        except Exception as exc:
            logger.warning("Telegram 2FA failed: %s", type(exc).__name__)
            raise ValueError("两步验证密码错误") from None
        await self._persist_authorized(self.client)
        return self.account_state()

    async def _persist_authorized(self, client: Any) -> None:
        me = await client.get_me()
        self.sessions.save(client.session.save())
        display_name = " ".join(
            item for item in (getattr(me, "first_name", None), getattr(me, "last_name", None))
            if item
        ).strip()
        self._save_state(
            status="completed", display_name=display_name or None,
            username=getattr(me, "username", None), user_id=str(getattr(me, "id", "")),
            qr_token_hash=None, qr_expires_at=None, last_error_code=None,
        )

    async def logout(self) -> None:
        async with self._lock:
            if self._qr_waiter:
                self._qr_waiter.cancel()
                self._qr_waiter = None
            if self.client:
                try:
                    await self.client.log_out()
                except Exception:
                    await self.client.disconnect()
                self.client = None
            self.sessions.clear()
            self._save_state(
                status="logged_out", display_name=None, username=None,
                user_id=None, qr_token_hash=None, qr_expires_at=None,
                last_error_code=None,
            )

    async def close(self) -> None:
        if self._qr_waiter:
            self._qr_waiter.cancel()
        if self.client:
            await self.client.disconnect()
            self.client = None

    async def _authorized_client(self) -> Any:
        if self.client and await self.client.is_user_authorized():
            return self.client
        if await self.restore():
            return self.client
        raise ValueError("Telegram 用户账号未登录")

    @staticmethod
    def split_channel_inputs(raw: str) -> List[str]:
        values = re.split(r"[\n,，;；]+", raw or "")
        return list(dict.fromkeys(value.strip() for value in values if value.strip()))

    @staticmethod
    def _channel_ref(value: str) -> Dict[str, Any]:
        raw = value.strip()
        if re.fullmatch(r"-100\d+", raw):
            return {"kind": "id", "value": int(raw[4:])}
        if raw.startswith("@"):
            return {"kind": "username", "value": raw[1:]}
        if raw.lower().startswith("tg://resolve"):
            query = urlsplit(raw).query
            match = re.search(r"(?:^|&)domain=([^&]+)", query)
            if match:
                return {"kind": "username", "value": match.group(1)}
        prepared = raw if "://" in raw else f"https://{raw}"
        parts = urlsplit(prepared)
        if parts.netloc.lower() in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            bits = [bit for bit in parts.path.split("/") if bit]
            if not bits:
                raise ValueError("频道链接缺少标识")
            if bits[0] in {"joinchat", "+"} or bits[0].startswith("+"):
                invite = bits[-1].lstrip("+")
                return {"kind": "invite", "value": invite}
            if bits[0] == "c" and len(bits) >= 2 and bits[1].isdigit():
                return {"kind": "id", "value": int(bits[1])}
            if bits[0] == "s" and len(bits) >= 2:
                return {"kind": "username", "value": bits[1]}
            return {"kind": "username", "value": bits[0]}
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", raw):
            return {"kind": "username_or_title", "value": raw}
        return {"kind": "title", "value": raw}

    async def preview_channels(self, raw: str) -> List[Dict[str, Any]]:
        client = await self._authorized_client()
        dialogs = None
        results = []
        for original in self.split_channel_inputs(raw):
            try:
                ref = self._channel_ref(original)
                if ref["kind"] == "invite":
                    invite = await client(CheckChatInviteRequest(ref["value"]))
                    if ChatInviteAlready and isinstance(invite, ChatInviteAlready):
                        results.append(self._channel_preview(invite.chat, "available"))
                    else:
                        results.append({
                            "status": "not_joined",
                            "title": getattr(invite, "title", "私有频道"),
                            "display": f"{getattr(invite, 'title', '私有频道')} · 私有频道 · 尚未加入",
                            "canSave": False,
                        })
                    continue
                if ref["kind"] in {"title", "username_or_title"}:
                    if dialogs is None:
                        dialogs = await client.get_dialogs()
                    exact = [
                        dialog.entity for dialog in dialogs
                        if (getattr(dialog, "name", "") or "").casefold() == ref["value"].casefold()
                    ]
                    if len(exact) == 1:
                        entity = exact[0]
                    elif len(exact) > 1:
                        results.append({
                            "status": "ambiguous",
                            "display": "存在多个同名频道，请使用 @username 或链接",
                            "canSave": False,
                        })
                        continue
                    elif ref["kind"] == "username_or_title":
                        entity = await client.get_entity(ref["value"])
                    else:
                        raise ValueError("未找到已加入的同名频道")
                elif ref["kind"] == "id":
                    entity = await client.get_entity(PeerChannel(ref["value"]))
                else:
                    entity = await client.get_entity(ref["value"])
                results.append(self._channel_preview(entity, "available"))
            except Exception as exc:
                logger.warning("Telegram channel preview failed: %s", type(exc).__name__)
                results.append({
                    "status": "unavailable",
                    "display": "频道不可访问或格式无法识别", "canSave": False,
                })
        return results

    @staticmethod
    def _channel_preview(entity: Any, status: str) -> Dict[str, Any]:
        channel_id = str(getattr(entity, "id", ""))
        title = str(getattr(entity, "title", None) or getattr(entity, "first_name", "频道"))
        username = getattr(entity, "username", None)
        kind = "public" if username else "private"
        suffix = f"@{username} · 公共频道" if username else f"私有频道 · ID …{channel_id[-4:]}"
        return {
            "status": status, "channelId": channel_id,
            "title": title, "username": username, "kind": kind,
            "display": f"{title} · {suffix}", "canSave": bool(channel_id),
        }

    def upsert_channels(
        self, items: Iterable[Dict[str, Any]], category: Optional[str] = None,
        trust_score: int = 50,
    ) -> int:
        count = 0
        now = iso()
        with self.conn:
            for item in items:
                if not item.get("canSave") or not item.get("channelId"):
                    continue
                channel_id = str(item["channelId"])
                row = self.conn.execute(
                    "SELECT id FROM telegram_channel WHERE channel_id = ?", (channel_id,)
                ).fetchone()
                record_id = row["id"] if row else str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO telegram_channel
                       (id, channel_id, title, username, kind, category, trust_score,
                        enabled, access_state, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'available', ?, ?)
                       ON CONFLICT(channel_id) DO UPDATE SET
                         title=excluded.title, username=excluded.username,
                         kind=excluded.kind, category=excluded.category,
                         trust_score=excluded.trust_score, enabled=1,
                         access_state='available', updated_at=excluded.updated_at""",
                    (
                        record_id, channel_id, item["title"], item.get("username"),
                        item.get("kind") or "private", category,
                        max(0, min(int(trust_score), 100)), now, now,
                    ),
                )
                count += 1
        return count

    def channels(self) -> List[Dict[str, Any]]:
        return [
            {
                **dict(row),
                "enabled": bool(row["enabled"]),
                "display": (
                    f"{row['title']} · @{row['username']} · 公共频道"
                    if row["username"]
                    else f"{row['title']} · 私有频道 · ID …{row['channel_id'][-4:]}"
                ),
            }
            for row in self.conn.execute(
                "SELECT * FROM telegram_channel ORDER BY enabled DESC, title COLLATE NOCASE"
            ).fetchall()
        ]

    def enqueue_sync(self, channel_id: str, mode: str = "incremental") -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM telegram_channel WHERE id = ? OR channel_id = ? LIMIT 1",
            (channel_id, channel_id),
        ).fetchone()
        if not row:
            raise KeyError(channel_id)
        existing = self.conn.execute(
            """SELECT id FROM telegram_sync_job WHERE channel_id = ?
               AND state IN ('pending', 'running')""",
            (row["id"],),
        ).fetchone()
        if existing:
            return {"id": existing["id"], "created": False}
        now = iso()
        job_id = str(uuid.uuid4())
        with self.conn:
            self.conn.execute(
                """INSERT INTO telegram_sync_job
                   (id, channel_id, mode, state, priority, since_at, limit_count,
                    next_run_at, created_at, updated_at)
                   VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)""",
                (
                    job_id, row["id"], mode, 20 if mode == "backfill" else 50,
                    iso(utcnow() - timedelta(days=30)) if mode == "backfill" else None,
                    1000 if mode == "backfill" else 500,
                    now, now, now,
                ),
            )
        return {"id": job_id, "created": True}

    def enqueue_due_incremental(self) -> int:
        cutoff = iso(utcnow() - timedelta(minutes=10))
        rows = self.conn.execute(
            """SELECT id FROM telegram_channel
               WHERE enabled = 1 AND access_state = 'available'
                 AND (last_synced_at IS NULL OR last_synced_at <= ?)
               ORDER BY COALESCE(last_synced_at, created_at) LIMIT 10""",
            (cutoff,),
        ).fetchall()
        return sum(int(self.enqueue_sync(row["id"])["created"]) for row in rows)

    def prepare_recent_index(
        self, parent_job_id: str, since_at: str, channel_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Snapshot enabled channels for one resumable 30-day import."""
        if channel_id:
            rows = self.conn.execute(
                """SELECT id FROM telegram_channel WHERE enabled = 1
                   AND (id = ? OR channel_id = ?) ORDER BY created_at, id""",
                (channel_id, channel_id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT id FROM telegram_channel WHERE enabled = 1
                   ORDER BY created_at, id"""
            ).fetchall()
        if not rows:
            raise ValueError("没有已启用的 Telegram 频道")
        now = iso()
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """INSERT OR IGNORE INTO telegram_recent_index_channel
                       (id, parent_job_id, channel_id, since_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), parent_job_id, row["id"], since_at, now, now),
                )
            # Retrying a failed parent resumes its saved cursor rather than
            # restarting the 30-day window or leaving the parent permanently
            # failed because of a historical child state.
            self.conn.execute(
                """UPDATE telegram_recent_index_channel SET state = 'pending',
                   attempt_count = 0, next_run_at = NULL, last_error_code = NULL,
                   updated_at = ? WHERE parent_job_id = ? AND state = 'failed'""",
                (now, parent_job_id),
            )
        return self.recent_index_status(parent_job_id)

    def recent_index_status(self, parent_job_id: Optional[str] = None) -> Dict[str, Any]:
        if not parent_job_id:
            row = self.conn.execute(
                """SELECT parent_job_id FROM telegram_recent_index_channel
                   ORDER BY updated_at DESC LIMIT 1"""
            ).fetchone()
            parent_job_id = row["parent_job_id"] if row else None
        if not parent_job_id:
            return {
                "jobId": None, "state": "idle", "channelCount": 0,
                "completedChannels": 0, "processedCount": 0,
                "resourceCount": 0, "uniqueResourceCount": 0,
                "duplicateCount": 0, "channels": [],
            }
        rows = self.conn.execute(
            """SELECT run.*, channel.title AS channel_title
               FROM telegram_recent_index_channel AS run
               JOIN telegram_channel AS channel ON channel.id = run.channel_id
               WHERE run.parent_job_id = ? ORDER BY run.created_at, run.channel_id""",
            (parent_job_id,),
        ).fetchall()
        items = [dict(row) for row in rows]
        terminal = {"completed", "skipped", "cancelled"}
        failed = any(row["state"] == "failed" for row in items)
        active = any(
            row["state"] == "running"
            or (row["state"] == "pending" and not row.get("next_run_at"))
            for row in items
        )
        waiting = any(
            row.get("next_run_at") for row in items if row["state"] == "pending"
        )
        retrying = any(
            row["state"] == "pending"
            and row.get("next_run_at")
            and row.get("last_error_code")
            for row in items
        )
        if failed:
            overall_state = "failed"
        elif active:
            overall_state = "running"
        elif retrying:
            overall_state = "waiting_retry"
        elif waiting:
            overall_state = "queued"
        elif items and all(row["state"] == "cancelled" for row in items):
            overall_state = "cancelled"
        else:
            overall_state = "completed"
        return {
            "jobId": parent_job_id,
            "state": overall_state,
            "channelCount": len(items),
            "completedChannels": sum(row["state"] in terminal for row in items),
            "processedCount": sum(int(row["processed_count"] or 0) for row in items),
            "resourceCount": sum(int(row["resource_count"] or 0) for row in items),
            "uniqueResourceCount": sum(int(row["unique_resource_count"] or 0) for row in items),
            "duplicateCount": sum(int(row["duplicate_count"] or 0) for row in items),
            "bodyLinkCount": sum(int(row.get("body_link_count") or 0) for row in items),
            "entityLinkCount": sum(int(row.get("entity_link_count") or 0) for row in items),
            "buttonLinkCount": sum(int(row.get("button_link_count") or 0) for row in items),
            "unresolved115Count": sum(int(row.get("unresolved_115_count") or 0) for row in items),
            "sinceAt": items[0]["since_at"] if items else None,
            "nextRunAt": min(
                (str(row["next_run_at"]) for row in items if row.get("next_run_at")),
                default=None,
            ),
            "channels": [
                {
                    "id": row["channel_id"], "title": row["channel_title"],
                    "state": row["state"], "processedCount": int(row["processed_count"] or 0),
                    "resourceCount": int(row["resource_count"] or 0),
                    "uniqueResourceCount": int(row["unique_resource_count"] or 0),
                    "duplicateCount": int(row["duplicate_count"] or 0),
                    "bodyLinkCount": int(row.get("body_link_count") or 0),
                    "entityLinkCount": int(row.get("entity_link_count") or 0),
                    "buttonLinkCount": int(row.get("button_link_count") or 0),
                    "unresolved115Count": int(row.get("unresolved_115_count") or 0),
                    "oldestMessageAt": row.get("oldest_message_at"),
                    "nextRunAt": row.get("next_run_at"),
                    "lastErrorCode": row.get("last_error_code"),
                }
                for row in items
            ],
        }

    def cancel_recent_index(self, parent_job_id: str) -> int:
        """Stop unclaimed channel runs without deleting their cursors or audit data."""
        now = iso()
        with self.conn:
            return self.conn.execute(
                """UPDATE telegram_recent_index_channel
                   SET state = 'cancelled', next_run_at = NULL, completed_at = ?, updated_at = ?
                   WHERE parent_job_id = ? AND state IN ('pending', 'running')""",
                (now, now, parent_job_id),
            ).rowcount

    async def process_recent_index_chunk(
        self,
        parent_job_id: str,
        progress: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Index one bounded page so the shared JobCenter worker can yield."""
        now = iso()
        row = self.conn.execute(
            """SELECT run.*, channel.channel_id AS telegram_id, channel.username,
                      channel.title, channel.trust_score, channel.enabled
               FROM telegram_recent_index_channel AS run
               JOIN telegram_channel AS channel ON channel.id = run.channel_id
               WHERE run.parent_job_id = ? AND run.state = 'pending'
                 AND (run.next_run_at IS NULL OR run.next_run_at <= ?)
               ORDER BY run.created_at, run.channel_id LIMIT 1""",
            (parent_job_id, now),
        ).fetchone()
        if not row:
            return self.recent_index_status(parent_job_id)
        run = dict(row)
        if not run["enabled"]:
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = 'skipped',
                       completed_at = ?, updated_at = ? WHERE id = ?""",
                    (now, now, run["id"]),
                )
            return self.recent_index_status(parent_job_id)

        try:
            client = await self._authorized_client()
            entity = await self._channel_entity(client, str(run["telegram_id"]))
            live_title = str(getattr(entity, "title", None) or run["title"])
            live_username = str(getattr(entity, "username", None) or "").strip() or None
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = 'running',
                       attempt_count = attempt_count + 1, updated_at = ? WHERE id = ?""",
                    (iso(), run["id"]),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET title = ?, username = ?, updated_at = ?
                       WHERE id = ?""",
                    (live_title, live_username, iso(), run["channel_id"]),
                )

            since_at = datetime.fromisoformat(run["since_at"])
            cursor = int(run.get("cursor_max_id") or 0)
            processed = resources = unique_resources = duplicates = 0
            body_links = entity_links = button_links = unresolved_115 = 0
            oldest_message_at = run.get("oldest_message_at")
            next_cursor = cursor
            reached_cutoff = False
            async for message in client.iter_messages(
                entity, limit=RECENT_INDEX_BATCH_SIZE, max_id=cursor or 0,
            ):
                if self._is_deleted_message(message):
                    self._mark_explicitly_deleted_message(run["channel_id"], message)
                    continue
                message_date = getattr(message, "date", None)
                if not message_date or message_date < since_at:
                    reached_cutoff = True
                    break
                processed += 1
                message_id = int(message.id)
                next_cursor = message_id
                oldest_message_at = message_date.isoformat()
                text = str(
                    getattr(message, "message", None)
                    or getattr(message, "raw_text", None)
                    or getattr(message, "text", None)
                    or ""
                )
                extracted = self._extract_links(message, text)
                urls = extracted.share_urls
                body_links += extracted.body_count
                entity_links += extracted.entity_count
                button_links += extracted.button_count
                unresolved_115 += extracted.unresolved_115_count
                if not urls:
                    # A normal message, an edited message, or a newly supported
                    # link representation must never be treated as a deletion.
                    # Only Telegram's explicit deleted-message signal may disable
                    # an existing origin.
                    continue
                access_code = self._extract_access_code(text)
                if not access_code and getattr(message, "reply_to_msg_id", None):
                    reply = await client.get_messages(entity, ids=message.reply_to_msg_id)
                    access_code = self._extract_access_code(
                        str(getattr(reply, "message", None) or "")
                    )
                message_row_id = self._save_message(run["channel_id"], message, text, len(urls))
                source_url = (
                    f"https://t.me/{live_username}/{message.id}" if live_username else None
                )
                for share_url in urls:
                    share_hash = resource_share_hash(share_url)
                    existed = self.conn.execute(
                        "SELECT id FROM resource_item WHERE share_hash = ?", (share_hash,)
                    ).fetchone()
                    resource_id, origin_id = self.catalog.ingest(
                        "telegram", text[:512] or live_title, share_url,
                        source_key=f"telegram:{run['telegram_id']}:{share_hash}",
                        source_name=live_title, source_url=source_url,
                        access_code=access_code, published_at=message_date.isoformat(),
                        trust_score=int(run.get("trust_score") or 50),
                        metadata={
                            "telegramMessageId": message_row_id,
                            "telegramChannelId": run["telegram_id"],
                            "multiLinkAmbiguous": len(urls) > 1,
                        },
                    )
                    with self.conn:
                        inserted = self.conn.execute(
                            """INSERT OR IGNORE INTO telegram_resource_occurrence
                               (id, resource_id, origin_id, telegram_message_id, channel_id,
                                message_id, share_hash, source_url, published_at, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                str(uuid.uuid4()), resource_id, origin_id, message_row_id,
                                run["channel_id"], message_id, share_hash, source_url,
                                message_date.isoformat(), iso(), iso(),
                            ),
                        ).rowcount
                        latest_metadata = json.dumps({
                            "telegramMessageId": message_row_id,
                            "telegramChannelId": run["telegram_id"],
                        }, ensure_ascii=False)
                        self.conn.execute(
                            """UPDATE resource_origin SET
                               source_url = CASE WHEN published_at IS NULL OR published_at <= ?
                                                   THEN ? ELSE source_url END,
                               published_at = CASE WHEN published_at IS NULL OR published_at <= ?
                                                   THEN ? ELSE published_at END,
                               metadata_json = CASE WHEN published_at IS NULL OR published_at <= ?
                                                    THEN ? ELSE metadata_json END,
                               enabled = 1, last_seen_at = ? WHERE id = ?""",
                            (
                                message_date.isoformat(), source_url,
                                message_date.isoformat(), message_date.isoformat(),
                                message_date.isoformat(), latest_metadata, iso(), origin_id,
                            ),
                        )
                    resources += 1
                    unique_resources += int(existed is None)
                    duplicates += int(existed is not None or not inserted)
            cancelled = bool(cancel_check and cancel_check())
            completed = (reached_cutoff or processed < RECENT_INDEX_BATCH_SIZE) and not cancelled
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = ?, cursor_max_id = ?,
                       processed_count = processed_count + ?, resource_count = resource_count + ?,
                       unique_resource_count = unique_resource_count + ?, duplicate_count = duplicate_count + ?,
                       body_link_count = body_link_count + ?, entity_link_count = entity_link_count + ?,
                       button_link_count = button_link_count + ?, unresolved_115_count = unresolved_115_count + ?,
                       oldest_message_at = ?, next_run_at = ?, last_error_code = NULL,
                       completed_at = ?, updated_at = ? WHERE id = ?""",
                    (
                        "cancelled" if cancelled else "completed" if completed else "pending", next_cursor,
                        processed, resources, unique_resources, duplicates,
                        body_links, entity_links, button_links, unresolved_115,
                        oldest_message_at,
                        None if completed or cancelled else iso(utcnow() + timedelta(seconds=RECENT_INDEX_PAGE_DELAY_SECONDS)),
                        iso() if completed or cancelled else None, iso(), run["id"],
                    ),
                )
            if progress:
                progress(processed)
            result = self.recent_index_status(parent_job_id)
            result["chunkProcessedCount"] = processed
            result["chunkResourceCount"] = resources
            result["chunkUniqueResourceCount"] = unique_resources
            result["chunkBodyLinkCount"] = body_links
            result["chunkEntityLinkCount"] = entity_links
            result["chunkButtonLinkCount"] = button_links
            result["chunkUnresolved115Count"] = unresolved_115
            return result
        except FloodWaitError as exc:
            delay = max(1, int(getattr(exc, "seconds", 60)))
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = 'pending',
                       next_run_at = ?, last_error_code = 'flood_wait', updated_at = ? WHERE id = ?""",
                    (iso(utcnow() + timedelta(seconds=delay)), iso(), run["id"]),
                )
            return self.recent_index_status(parent_job_id)
        except ValueError:
            raise
        except Exception as exc:
            attempts = int(run.get("attempt_count") or 0) + 1
            retry_at = iso(utcnow() + timedelta(seconds=30))
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = ?, next_run_at = ?,
                       last_error_code = ?, updated_at = ? WHERE id = ?""",
                    (
                        "failed" if attempts >= 3 else "pending",
                        None if attempts >= 3 else retry_at,
                        type(exc).__name__.lower(), iso(), run["id"],
                    ),
                )
            return self.recent_index_status(parent_job_id)

    async def process_one_sync(
        self,
        progress: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        now = iso()
        row = self.conn.execute(
            """SELECT job.*, channel.channel_id AS telegram_id,
                      channel.username, channel.title, channel.trust_score,
                      channel.last_message_id
               FROM telegram_sync_job job
               JOIN telegram_channel channel ON channel.id = job.channel_id
               WHERE job.state = 'pending'
                 AND (job.next_run_at IS NULL OR job.next_run_at <= ?)
                 AND (job.lease_until IS NULL OR job.lease_until <= ?)
               ORDER BY job.priority, job.created_at LIMIT 1""",
            (now, now),
        ).fetchone()
        if not row:
            return False
        job = dict(row)
        with self.conn:
            self.conn.execute(
                """UPDATE telegram_sync_job SET state = 'running',
                   lease_until = ?, updated_at = ? WHERE id = ?""",
                (iso(utcnow() + timedelta(minutes=10)), now, job["id"]),
            )
        try:
            await self._sync_channel(job, progress, cancel_check)
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_sync_job SET state = 'completed',
                       lease_until = NULL, completed_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (iso(), iso(), job["id"]),
                )
            return True
        except FloodWaitError as exc:
            wait = max(1, int(getattr(exc, "seconds", 60)))
            until = iso(utcnow() + timedelta(seconds=wait))
            self._save_state(flood_wait_until=until, last_error_code="flood_wait")
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_sync_job SET state = 'pending',
                       lease_until = NULL, next_run_at = ?, attempt_count = attempt_count + 1,
                       updated_at = ? WHERE id = ?""",
                    (until, iso(), job["id"]),
                )
            return True
        except Exception as exc:
            logger.warning("Telegram channel sync failed: %s", type(exc).__name__)
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_sync_job SET state = 'failed', lease_until = NULL,
                       attempt_count = attempt_count + 1, updated_at = ? WHERE id = ?""",
                    (iso(), job["id"]),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET access_state = 'error',
                       last_error_code = 'sync_failed', updated_at = ? WHERE id = ?""",
                    (iso(), job["channel_id"]),
                )
            return True

    async def _sync_channel(
        self,
        job: Dict[str, Any],
        progress: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        client = await self._authorized_client()
        entity = await self._channel_entity(client, str(job["telegram_id"]))
        live_title = str(getattr(entity, "title", None) or job["title"])
        live_username = str(getattr(entity, "username", None) or "").strip() or None
        with self.conn:
            self.conn.execute(
                """UPDATE telegram_channel SET title = ?, username = ?,
                   updated_at = ? WHERE id = ?""",
                (live_title, live_username, iso(), job["channel_id"]),
            )
        since_at = (
            datetime.fromisoformat(job["since_at"]) if job.get("since_at") else None
        )
        min_id = int(job.get("last_message_id") or 0)
        processed = resources = 0
        max_message_id = min_id
        seen_ids = set()
        iterator_options: Dict[str, Any] = {"limit": int(job["limit_count"])}
        # Once a high-water mark exists, read oldest unseen messages first.
        # This advances safely through high-volume channels instead of setting
        # the watermark to the newest page and silently skipping a backlog.
        if job["mode"] == "incremental" and min_id:
            iterator_options.update({"min_id": min_id, "reverse": True})
        async for message in client.iter_messages(entity, **iterator_options):
            if self._is_deleted_message(message):
                self._mark_explicitly_deleted_message(job["channel_id"], message)
                continue
            if since_at and message.date < since_at:
                break
            processed += 1
            seen_ids.add(int(message.id))
            max_message_id = max(max_message_id, int(message.id))
            text = str(
                getattr(message, "message", None)
                or getattr(message, "raw_text", None)
                or getattr(message, "text", None)
                or ""
            )
            urls = self._extract_links(message, text).share_urls
            if not urls:
                if processed % 100 == 0:
                    if progress:
                        progress(processed)
                    if cancel_check and cancel_check():
                        break
                    await asyncio.sleep(2)
                continue
            access_code = self._extract_access_code(text)
            if not access_code and getattr(message, "reply_to_msg_id", None):
                reply = await client.get_messages(entity, ids=message.reply_to_msg_id)
                access_code = self._extract_access_code(
                    str(getattr(reply, "message", None) or "")
                )
            message_row_id = self._save_message(job["channel_id"], message, text, len(urls))
            for share_url in urls:
                source_url = (
                    f"https://t.me/{live_username}/{message.id}"
                    if live_username else None
                )
                self.catalog.ingest(
                    "telegram", text[:512] or live_title, share_url,
                    source_key=f"{job['telegram_id']}:{message.id}:{resource_share_hash(share_url)}",
                    source_name=live_title, source_url=source_url,
                    access_code=access_code, published_at=message.date.isoformat(),
                    trust_score=int(job.get("trust_score") or 50),
                    metadata={
                        "telegramMessageId": message_row_id,
                        "multiLinkAmbiguous": len(urls) > 1,
                    },
                )
                resources += 1
            if processed % 100 == 0:
                if progress:
                    progress(processed)
                if cancel_check and cancel_check():
                    break
                await asyncio.sleep(2)
        if seen_ids:
            lower, upper = min(seen_ids), max(seen_ids)
            present_rows = self.conn.execute(
                """SELECT id, message_id FROM telegram_message
                   WHERE channel_id = ? AND message_id BETWEEN ? AND ?""",
                (job["channel_id"], lower, upper),
            ).fetchall()
            for row in present_rows:
                if int(row["message_id"]) not in seen_ids:
                    self._mark_message_deleted(row["id"])
        with self.conn:
            self.conn.execute(
                """UPDATE telegram_channel SET last_message_id = ?,
                   last_synced_at = ?, access_state = 'available',
                   last_error_code = NULL, updated_at = ? WHERE id = ?""",
                (max_message_id, iso(), iso(), job["channel_id"]),
            )
            self.conn.execute(
                """INSERT INTO telegram_sync_event
                   (id, channel_id, kind, status, detail, message_count,
                    resource_count, created_at)
                   VALUES (?, ?, ?, 'success', NULL, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), job["channel_id"], job["mode"],
                    processed, resources, iso(),
                ),
            )

    async def _channel_entity(self, client: Any, telegram_id: str) -> Any:
        """Reuse one resolved entity per channel for bounded index chunks."""
        cached = self._channel_entities.get(telegram_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        entity = await client.get_entity(PeerChannel(int(telegram_id)))
        self._channel_entities[telegram_id] = (
            time.monotonic() + CHANNEL_ENTITY_CACHE_SECONDS, entity,
        )
        return entity

    @staticmethod
    def _clean_link_text(value: Any) -> str:
        """Normalize only presentation artifacts; never resolve external URLs."""
        normalized = unicodedata.normalize("NFKC", html.unescape(str(value or "")))
        return re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", normalized)

    @classmethod
    def _share_values(cls, value: Any) -> List[str]:
        clean = cls._clean_link_text(value)
        return [
            match.group(0) if match.group(0).lower().startswith(("http://", "https://", "code115://"))
            else f"https://{match.group(0)}"
            for match in SHARE_RE.finditer(clean)
        ]

    @classmethod
    def _unresolved_115_values(cls, value: Any) -> List[str]:
        clean = cls._clean_link_text(value)
        return [
            match.group(0) for match in HOSTED_115_RE.finditer(clean)
            if not cls._share_values(match.group(0))
        ]

    @staticmethod
    def _entity_text(text: str, entity: Any) -> str:
        """Telegram offsets are UTF-16 code units, not Python character offsets."""
        offset = getattr(entity, "offset", None)
        length = getattr(entity, "length", None)
        if not isinstance(offset, int) or not isinstance(length, int) or length <= 0:
            return ""
        raw = text.encode("utf-16-le")
        return raw[offset * 2:(offset + length) * 2].decode("utf-16-le", "ignore")

    @staticmethod
    def _is_deleted_message(message: Any) -> bool:
        return type(message).__name__ == "MessageEmpty"

    def _mark_explicitly_deleted_message(self, channel_id: str, message: Any) -> None:
        message_id = getattr(message, "id", None)
        if not isinstance(message_id, int):
            return
        existing = self.conn.execute(
            "SELECT id FROM telegram_message WHERE channel_id = ? AND message_id = ?",
            (channel_id, message_id),
        ).fetchone()
        if existing:
            self._mark_message_deleted(existing["id"])

    @classmethod
    def _extract_links(cls, message: Any, text: str) -> TelegramLinkExtraction:
        body_values = cls._share_values(text)
        unresolved = set(cls._unresolved_115_values(text))
        entity_values: List[str] = []
        button_values: List[str] = []
        for entity in getattr(message, "entities", None) or []:
            explicit = getattr(entity, "url", None)
            entity_values.extend(cls._share_values(explicit or cls._entity_text(text, entity)))
            unresolved.update(cls._unresolved_115_values(explicit or cls._entity_text(text, entity)))

        def collect_buttons(value: Any) -> None:
            if isinstance(value, (list, tuple)):
                for nested in value:
                    collect_buttons(nested)
                return
            url = getattr(value, "url", None)
            if url:
                button_values.extend(cls._share_values(url))
                unresolved.update(cls._unresolved_115_values(url))

        collect_buttons(getattr(message, "buttons", None) or [])
        all_values = body_values + entity_values + button_values
        return TelegramLinkExtraction(
            share_urls=list(dict.fromkeys(all_values)),
            body_count=len(body_values),
            entity_count=len(entity_values),
            button_count=len(button_values),
            unresolved_115_count=len(unresolved),
        )

    @classmethod
    def _extract_urls(cls, message: Any, text: str) -> List[str]:
        """Compatibility surface for older callers and tests."""
        return cls._extract_links(message, text).share_urls

    @staticmethod
    def _extract_access_code(text: str) -> Optional[str]:
        match = ACCESS_RE.search(text or "")
        return match.group(1) if match else None

    def _save_message(self, channel_id: str, message: Any, text: str, count: int) -> str:
        row = self.conn.execute(
            "SELECT id FROM telegram_message WHERE channel_id = ? AND message_id = ?",
            (channel_id, int(message.id)),
        ).fetchone()
        record_id = row["id"] if row else str(uuid.uuid4())
        now = iso()
        excerpt = re.sub(ACCESS_RE, lambda m: m.group(0).replace(m.group(1), "****"), text)[:4096]
        message_date = getattr(message, "date", None)
        if message_date is None:
            raise ValueError("Telegram 消息缺少时间")
        edit_date = getattr(message, "edit_date", None)
        with self.conn:
            self.conn.execute(
                """INSERT INTO telegram_message
                   (id, channel_id, message_id, message_date, edited_at,
                    text_excerpt, reply_to_message_id, resource_count,
                    deleted, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                   ON CONFLICT(channel_id, message_id) DO UPDATE SET
                     edited_at=excluded.edited_at, text_excerpt=excluded.text_excerpt,
                     reply_to_message_id=excluded.reply_to_message_id,
                     resource_count=excluded.resource_count, deleted=0,
                     updated_at=excluded.updated_at""",
                (
                    record_id, channel_id, int(message.id), message_date.isoformat(),
                    edit_date.isoformat() if edit_date else None,
                    excerpt, getattr(message, "reply_to_msg_id", None),
                    int(count), now, now,
                ),
            )
        return record_id

    def _mark_message_deleted(self, message_row_id: str) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE telegram_message SET deleted = 1,
                   resource_count = 0, updated_at = ? WHERE id = ?""",
                (iso(), message_row_id),
            )
            origins = self.conn.execute(
                """SELECT DISTINCT origin_id FROM telegram_resource_occurrence
                   WHERE telegram_message_id = ? AND deleted = 0""",
                (message_row_id,),
            ).fetchall()
            self.conn.execute(
                """UPDATE telegram_resource_occurrence SET deleted = 1, updated_at = ?
                   WHERE telegram_message_id = ?""",
                (iso(), message_row_id),
            )
            for origin in origins:
                remaining = self.conn.execute(
                    """SELECT source_url, published_at, telegram_message_id
                       FROM telegram_resource_occurrence WHERE origin_id = ? AND deleted = 0
                       ORDER BY published_at DESC, message_id DESC LIMIT 1""",
                    (origin["origin_id"],),
                ).fetchone()
                if remaining:
                    self.conn.execute(
                        """UPDATE resource_origin SET enabled = 1, source_url = ?, published_at = ?,
                           metadata_json = ?, failure_code = NULL, failure_detail = NULL WHERE id = ?""",
                        (
                            remaining["source_url"], remaining["published_at"],
                            json.dumps({"telegramMessageId": remaining["telegram_message_id"]}),
                            origin["origin_id"],
                        ),
                    )
                else:
                    self.conn.execute(
                        """UPDATE resource_origin SET enabled = 0, failure_code = 'source_deleted',
                           failure_detail = 'Telegram 原消息已删除' WHERE id = ?""",
                        (origin["origin_id"],),
                    )
            # Compatibility for origins written before occurrence tracking.
            self.conn.execute(
                """UPDATE resource_origin SET enabled = 0, failure_code = 'source_deleted',
                   failure_detail = 'Telegram 原消息已删除'
                   WHERE provider = 'telegram'
                     AND json_extract(metadata_json, '$.telegramMessageId') = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM telegram_resource_occurrence occurrence
                         WHERE occurrence.origin_id = resource_origin.id AND occurrence.deleted = 0
                     )""",
                (message_row_id,),
            )

    def stats(self) -> Dict[str, Any]:
        channels = self.conn.execute(
            "SELECT COUNT(*) AS n FROM telegram_channel WHERE enabled = 1"
        ).fetchone()["n"]
        messages = self.conn.execute(
            "SELECT COUNT(*) AS n FROM telegram_message WHERE deleted = 0"
        ).fetchone()["n"]
        origins = self.conn.execute(
            "SELECT COUNT(*) AS n FROM resource_origin WHERE provider = 'telegram' AND enabled = 1"
        ).fetchone()["n"]
        last = self.conn.execute(
            "SELECT MAX(last_synced_at) AS value FROM telegram_channel"
        ).fetchone()["value"]
        queued = self.conn.execute(
            "SELECT COUNT(*) AS n FROM telegram_sync_job WHERE state IN ('pending', 'running')"
        ).fetchone()["n"]
        return {
            "channelCount": int(channels), "messageCount": int(messages),
            "resourceCount": int(origins), "syncQueueDepth": int(queued),
            "lastSyncedAt": last,
        }

    def clear_index(self, channel_id: Optional[str] = None) -> Dict[str, int]:
        with self.conn:
            if channel_id:
                channel = self.conn.execute(
                    "SELECT id FROM telegram_channel WHERE id = ? OR channel_id = ?",
                    (channel_id, channel_id),
                ).fetchone()
                if not channel:
                    raise KeyError(channel_id)
                origins = self.conn.execute(
                    """DELETE FROM resource_origin WHERE provider = 'telegram'
                       AND json_extract(metadata_json, '$.telegramMessageId') IN (
                         SELECT id FROM telegram_message WHERE channel_id = ?
                       )""",
                    (channel["id"],),
                ).rowcount
                messages = self.conn.execute(
                    "DELETE FROM telegram_message WHERE channel_id = ?", (channel["id"],)
                ).rowcount
                self.conn.execute(
                    "UPDATE telegram_channel SET last_message_id = 0, last_synced_at = NULL WHERE id = ?",
                    (channel["id"],),
                )
            else:
                origins = self.conn.execute(
                    "DELETE FROM resource_origin WHERE provider = 'telegram'"
                ).rowcount
                messages = self.conn.execute("DELETE FROM telegram_message").rowcount
                self.conn.execute(
                    "UPDATE telegram_channel SET last_message_id = 0, last_synced_at = NULL"
                )
            self.conn.execute(
                """DELETE FROM resource_item WHERE NOT EXISTS (
                     SELECT 1 FROM resource_origin WHERE resource_id = resource_item.id
                   )"""
            )
        return {"messages": messages, "origins": origins}

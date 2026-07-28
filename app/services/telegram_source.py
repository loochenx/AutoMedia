import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import uuid
from contextlib import suppress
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
    r"anxia\.com)/s/[A-Za-z0-9_-]+(?:\?[^\s<>'\"]*)?|code115://[A-Za-z0-9_-]+",
    re.I,
)
ACCESS_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|password)\s*[:：=]?\s*([A-Za-z0-9]{4,12})",
    re.I,
)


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
        entity = await client.get_entity(PeerChannel(int(job["telegram_id"])))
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
        async for message in client.iter_messages(
            entity, limit=int(job["limit_count"]),
        ):
            if since_at and message.date < since_at:
                break
            processed += 1
            seen_ids.add(int(message.id))
            max_message_id = max(max_message_id, int(message.id))
            text = str(getattr(message, "message", None) or "")
            urls = self._extract_urls(message, text)
            if not urls:
                existing = self.conn.execute(
                    """SELECT id FROM telegram_message
                       WHERE channel_id = ? AND message_id = ?""",
                    (job["channel_id"], int(message.id)),
                ).fetchone()
                if existing:
                    self._mark_message_deleted(existing["id"])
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

    @staticmethod
    def _extract_urls(message: Any, text: str) -> List[str]:
        values = list(SHARE_RE.findall(text))
        for entity in getattr(message, "entities", None) or []:
            url = getattr(entity, "url", None)
            match = SHARE_RE.search(str(url)) if url else None
            if match:
                values.append(match.group(0))
        for row in getattr(message, "buttons", None) or []:
            for button in row:
                url = getattr(button, "url", None)
                match = SHARE_RE.search(str(url)) if url else None
                if match:
                    values.append(match.group(0))
        return list(dict.fromkeys(
            value if value.startswith(("http://", "https://", "code115://"))
            else f"https://{value}"
            for value in values
        ))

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
            self.conn.execute(
                """UPDATE resource_origin SET enabled = 0, failure_code = 'source_deleted',
                   failure_detail = 'Telegram 原消息已删除'
                   WHERE provider = 'telegram'
                     AND json_extract(metadata_json, '$.telegramMessageId') = ?""",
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

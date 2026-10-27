import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set
from urllib.parse import unquote

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - the production image installs it.
    Fernet = None  # type: ignore[assignment, misc]  # 可选依赖缺失时的运行期兜底，非真实类型
    InvalidToken = ValueError  # type: ignore[assignment, misc]  # 同上

from app.config import AppConfig, AppPaths, CredentialStore
from app.domain import (
    ACCESS_CODE_RE, URL_BOUNDARY_RE,
    clean_link_text, extract_resource_references, extract_share_references,
    is_115_share, resource_share_hash, safe_urlsplit,
    standalone_access_code, unresolved_115_values,
)
# The reference itself says nothing about Telegram -- it is a link, a code and
# where in the message they were found.  It lives in app.domain now so a
# hand-pasted message reaches exactly the same parser; the old name stays
# because every call site in this module reads better with it.
from app.domain import ResourceLinkReference as TelegramShareReference
from app.pipeline_store import iso, utcnow
from app.profiling import TIMINGS, blocking_span, span
from app.resource_catalog import ResourceCatalog
from app.security import redact_sensitive

try:
    from telethon import TelegramClient, errors as telegram_errors
    from telethon.errors import FloodWaitError, SessionPasswordNeededError
    from telethon.sessions import StringSession
    from telethon.tl.functions.messages import CheckChatInviteRequest
    from telethon.tl.types import ChatInviteAlready, PeerChannel
except ImportError:  # pragma: no cover
    TelegramClient = None
    telegram_errors = None
    FloodWaitError = SessionPasswordNeededError = RuntimeError
    StringSession = CheckChatInviteRequest = ChatInviteAlready = PeerChannel = None


logger = logging.getLogger("telegram.source")


class TelegramChannelEntityUnavailable(RuntimeError):
    code = "channel_entity_unavailable"


class TelegramConnectionUnavailable(RuntimeError):
    pass

TG_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>'\"]+|"
    r"tg://resolve\?[^\s<>'\"]+|^-100\d+$|^@\w+$",
    re.I,
)
URL_ACCESS_RE = re.compile(
    r"(?i)([?&](?:password|pwd|passcode|access[_-]?code|accesscode|p)=)[^&#\s]+"
)
RECENT_INDEX_BATCH_SIZE = 100
RECENT_INDEX_PAGE_DELAY_SECONDS = 2
CHANNEL_ENTITY_CACHE_SECONDS = 600
# 增量同步多久轮一次。最初是 10 分钟，实测太密：近 7 天 2629 次增量同步里只有
# 100 次（3%）真收到了新资源，其余每一次都照付一遍解频道实体、抢 Telegram 锁
# 和收尾入库的开销——一天 432 轮，光 ``lock.telegram`` 就占住约 300 秒。1 小时
# 把这笔开销砍到六分之一，同时让最忙那个频道的峰值小时刚好关在单轮里。
INCREMENTAL_SYNC_INTERVAL = timedelta(hours=1)
# 一轮增量同步最多读多少条。**间隔一拉长这个数就必须跟着涨**：最忙的那个频道
# 日产 9546 条消息，500 条的老上限在 10 分钟一轮时就已经撞满过 14 次；改成一
# 小时一轮，单轮就得独自吞下一整个小时的产量，而峰值小时是 3006 条。
#
# 所以 5000 按的是**峰值**不是日均——给更凶的突发留四成余量。一轮真读满 5000
# 条约要 3 分钟，其中 100 秒是每 100 条一次的限速退避（那是在等不是在卡），
# 对 telegram_sync_job 十分钟的租约还有余量。
INCREMENTAL_SYNC_LIMIT = 5000
BACKFILL_SYNC_LIMIT = 1000
# A transient Telegram/proxy outage must not permanently disable a channel.
# Keep retries sparse so a broken proxy does not create a request storm.
TELEGRAM_SYNC_RETRY_DELAYS_SECONDS = (300, 900, 1800, 3600, 21600)
TERMINAL_CHANNEL_ERROR_CODES = {
    "channel_inaccessible", "channel_invalid", "channel_removed", "channel_banned",
}
# 逐条处理消息的循环里一个 await 都碰不到：解析是正则，落库是同步 SQLite，
# 取访问码那次 await 常规路径立刻就返回。telethon 一次送来 100 条，整批就是
# 一段不间断的同步代码。生产采样能直接看出后果：有 telegram_sync 的 5 分钟窗口
# loop.lag 涨 1.5-1.8 秒，没有的窗口涨 0.0-0.1 秒，而同期更耗时的
# subscription_reconcile 一点不加——它是真在等 I/O。
# 每这么多条主动让一次，最坏阻塞从半秒回到几十毫秒。
YIELD_EVERY_MESSAGES = 10


async def _yield_to_event_loop(scanned: int) -> None:
    """扫过 ``YIELD_EVERY_MESSAGES`` 条就把控制权交回事件循环。

    别和这些循环里原有的 ``asyncio.sleep(2)`` 混为一谈：那句是给 Telegram 的
    限速退避，隔 100 条才走一次，是在**降速**；这句睡的是 0，不降速，只是让
    HTTP 接口、流水线 worker 和 115 协调器的节流计时器有机会插进来跑。
    """
    if scanned % YIELD_EVERY_MESSAGES == 0:
        await asyncio.sleep(0)


@dataclass(frozen=True)
class TelegramLinkExtraction:
    """Safe, in-memory classification of one Telegram message's links."""

    references: List[TelegramShareReference]
    body_count: int = 0
    entity_count: int = 0
    button_count: int = 0
    unresolved_115_count: int = 0

    @property
    def share_urls(self) -> List[str]:
        """Compatibility view retained for existing index callers."""
        return [item.url for item in self.references]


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
        self._entity_client: Any = None
        self.restore_error: Optional[str] = None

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

    #: A successful login only ever writes "completed" (see
    #: ``_persist_authorized``); "authorized" is a legacy value kept so an
    #: old row still reads as logged in. Nothing writes it any more, which
    #: is why a check spelled ``status != "authorized"`` was true forever
    #: and made the bell warn 「Telegram 未登录」 at every poll.
    LOGGED_IN_STATUSES = frozenset({"authorized", "completed"})

    @classmethod
    def is_logged_in(cls, status: Any) -> bool:
        return status in cls.LOGGED_IN_STATUSES

    def account_state(self) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM telegram_account_state WHERE id = 1"
        ).fetchone()
        state = dict(row) if row else {"status": "logged_out"}
        channel_health = self.conn.execute(
            """SELECT
                 SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS total,
                 SUM(CASE WHEN enabled = 1 AND access_state = 'error' THEN 1 ELSE 0 END) AS errors,
                 SUM(CASE WHEN enabled = 1 AND access_state = 'retrying' THEN 1 ELSE 0 END) AS retrying,
                 MAX(CASE WHEN enabled = 1 THEN last_success_at END) AS last_success_at,
                 MAX(CASE WHEN enabled = 1 THEN last_attempt_at END) AS last_attempt_at,
                 MIN(CASE WHEN enabled = 1 AND access_state = 'retrying'
                          THEN next_retry_at END) AS next_retry_at,
                 MAX(CASE WHEN enabled = 1 THEN consecutive_failures ELSE 0 END)
                   AS consecutive_failures
               FROM telegram_channel"""
        ).fetchone()
        channel_count = int(channel_health["total"] or 0) if channel_health else 0
        channel_error_count = int(channel_health["errors"] or 0) if channel_health else 0
        channel_retrying_count = int(channel_health["retrying"] or 0) if channel_health else 0
        if channel_error_count:
            channel_status = "error"
        elif channel_retrying_count:
            channel_status = "retrying"
        else:
            channel_status = "ok"
        channel_issue = self.conn.execute(
            """SELECT last_error_code, last_failure_code FROM telegram_channel
               WHERE enabled = 1
                 AND (last_error_code IS NOT NULL OR last_failure_code IS NOT NULL)
               ORDER BY updated_at DESC LIMIT 1"""
        ).fetchone()
        return {
            "configured": self.configured(),
            "status": state.get("status") or "logged_out",
            "displayName": state.get("display_name"),
            "username": state.get("username"),
            "qrExpiresAt": state.get("qr_expires_at"),
            "floodWaitUntil": state.get("flood_wait_until"),
            "lastErrorCode": state.get("last_error_code"),
            "updatedAt": state.get("updated_at"),
            "channelHealth": channel_status,
            "channelCount": channel_count,
            "channelErrorCount": channel_error_count,
            "channelRetryingCount": channel_retrying_count,
            "lastChannelErrorCode": channel_issue["last_error_code"] if channel_issue else None,
            "lastSuccessAt": channel_health["last_success_at"] if channel_health else None,
            "lastAttemptAt": channel_health["last_attempt_at"] if channel_health else None,
            "nextRetryAt": channel_health["next_retry_at"] if channel_health else None,
            "consecutiveFailures": int(channel_health["consecutive_failures"] or 0)
            if channel_health else 0,
            "lastFailureCode": channel_issue["last_failure_code"]
            if channel_issue else None,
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
            device_model="MediaAuto", app_version="3.2",
            system_version="Python", sequential_updates=True,
            proxy=self._proxy_from_url(AppConfig.load().httpProxy),
            timeout=8, connection_retries=1, retry_delay=1,
        )
        try:
            await asyncio.wait_for(client.connect(), timeout=15)
        except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
            with suppress(Exception):
                await client.disconnect()
            raise TelegramConnectionUnavailable(
                "无法连接 Telegram，请检查系统设置中的代理地址"
            ) from exc
        except Exception:
            with suppress(Exception):
                await client.disconnect()
            raise
        return client

    @staticmethod
    def _proxy_from_url(raw_url: Optional[str]) -> Optional[Dict[str, Any]]:
        raw = (raw_url or "").strip()
        if not raw:
            return None
        parsed = safe_urlsplit(raw)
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
        self.restore_error = None
        session = self.sessions.load()
        if not self.configured() or not session:
            if self.configured() and self.sessions.session_path.exists():
                self.restore_error = "session_invalid"
                self._save_state(status="failed", last_error_code=self.restore_error)
            return False
        async with self._lock:
            if await self._client_ready():
                return True
            if self.client is not None:
                with suppress(Exception):
                    await self.client.disconnect()
                self.client = None
                self._channel_entities.clear()
                self._entity_client = None
            try:
                client = await self._make_client()
            except Exception as exc:
                if self._classify_sync_error(exc)[0] == "auth":
                    self.sessions.clear()
                    self.restore_error = "session_invalid"
                    self._save_state(status="logged_out", last_error_code="session_invalid")
                    return False
                # 连不上不是「会话坏了」，可这句话得有地方落——状态面板读的就是
                # ``restore_error``，不记下来，代理断掉的那一段界面上是全绿的。
                self.restore_error = redact_sensitive(str(exc))
                raise
            if not await client.is_user_authorized():
                await client.disconnect()
                self.sessions.clear()
                self.restore_error = "session_invalid"
                self._save_state(status="logged_out", last_error_code="session_invalid")
                return False
            self.client = client
            await self._persist_authorized(client)
            return True

    async def start_qr(self) -> Dict[str, Any]:
        async with self._lock:
            await self._cancel_qr_waiter()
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
                    await self._persist_authorized(self.client, recover_channels=True)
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
            await self._persist_authorized(self.client, recover_channels=True)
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
        await self._persist_authorized(self.client, recover_channels=True)
        return self.account_state()

    async def _persist_authorized(
        self, client: Any, *, recover_channels: bool = False,
    ) -> None:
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
        if not recover_channels:
            return
        now = iso()
        terminal_codes = sorted(TERMINAL_CHANNEL_ERROR_CODES)
        marks = ",".join("?" for _ in terminal_codes)
        with self.conn:
            self.conn.execute(
                f"""UPDATE telegram_channel
                       SET access_state = 'retrying', next_retry_at = ?,
                           consecutive_failures = 0, last_error_code = NULL,
                           last_failure_code = NULL, updated_at = ?
                     WHERE enabled = 1 AND access_state = 'error'
                       AND COALESCE(last_failure_code, last_error_code, '')
                           NOT IN ({marks})""",
                (now, now, *terminal_codes),
            )

    async def logout(self) -> None:
        async with self._lock:
            await self._cancel_qr_waiter()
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

    async def _cancel_qr_waiter(self) -> None:
        if self._qr_waiter:
            self._qr_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await self._qr_waiter
            self._qr_waiter = None

    async def close(self) -> None:
        await self._cancel_qr_waiter()
        if self.client:
            await self.client.disconnect()
            self.client = None
        self._channel_entities.clear()
        self._entity_client = None

    async def _client_ready(self) -> bool:
        """Whether ``self.client`` can actually carry a request right now.

        ``is_user_authorized`` caches its verdict, so a client whose socket
        has already died still answers True without touching the network.
        Asking about the connection first is what stops a dead client from
        being handed out to fail every request instantly.
        """
        client = self.client
        if not client or not client.is_connected():
            return False
        return bool(await client.is_user_authorized())

    async def _authorized_client(self) -> Any:
        if await self._client_ready():
            return self.client
        # Telethon stops retrying after ``connection_retries`` attempts and
        # then stays disconnected for good, so a proxy that blinked once
        # leaves the client dead until something reconnects it. One
        # deliberate attempt here is that something; if it fails, fall back
        # to rebuilding the session from disk.
        client = self.client
        if client and not client.is_connected():
            with suppress(asyncio.TimeoutError, ConnectionError, OSError):
                await asyncio.wait_for(client.connect(), timeout=15)
            if await self._client_ready():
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
            query = safe_urlsplit(raw).query
            match = re.search(r"(?:^|&)domain=([^&]+)", query)
            if match:
                return {"kind": "username", "value": match.group(1)}
        prepared = raw if "://" in raw else f"https://{raw}"
        parts = safe_urlsplit(prepared)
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
                    BACKFILL_SYNC_LIMIT if mode == "backfill" else INCREMENTAL_SYNC_LIMIT,
                    now, now, now,
                ),
            )
        return {"id": job_id, "created": True}

    def recover_sync_jobs(self) -> int:
        """Return child sync records abandoned by a previous process to the queue.

        The unified JobCenter owns the parent job, but the Telegram domain
        record has its own lease.  A process restart must clear that lease even
        when its timestamp has not elapsed yet; otherwise the recovered parent
        would wait forever on a child that belonged to the dead process.
        """
        now = iso()
        with self.conn:
            return self.conn.execute(
                """UPDATE telegram_sync_job
                   SET state = 'pending', lease_until = NULL,
                       next_run_at = ?, failure_code = NULL, updated_at = ?
                   WHERE state = 'running'""",
                (now, now),
            ).rowcount

    def recover_recent_index_channels(self) -> int:
        """Return channel rows abandoned mid-batch by a previous process.

        The picker claims only a ``pending`` row, so a row left ``running`` by
        a restart is invisible to it while ``recent_index_status`` still reads
        it as active.  The parent job then reschedules forever against a
        channel nobody advances.  Resuming is safe: ``cursor_max_id`` records
        how far the dead process actually got.
        """
        now = iso()
        with self.conn:
            return self.conn.execute(
                """UPDATE telegram_recent_index_channel
                   SET state = 'pending', next_run_at = NULL, updated_at = ?
                   WHERE state = 'running'""",
                (now,),
            ).rowcount

    def requeue_sync_job(
        self, job_id: str, next_run_at: Optional[str] = None,
        error_code: Optional[str] = None,
    ) -> bool:
        """Release one child after a bounded network operation times out."""
        now = iso()
        scheduled = next_run_at or now
        with self.conn:
            changed = self.conn.execute(
                """UPDATE telegram_sync_job
                   SET state = 'pending', lease_until = NULL,
                       next_run_at = ?, attempt_count = attempt_count + 1,
                       failure_code = ?,
                       updated_at = ?
                   WHERE id = ? AND state = 'running'""",
                (scheduled, error_code, now, job_id),
            ).rowcount
            if changed and error_code:
                self.conn.execute(
                    """UPDATE telegram_channel
                       SET access_state = 'retrying', last_error_code = ?,
                           last_failure_code = ?, next_retry_at = ?,
                           consecutive_failures = consecutive_failures + 1,
                           last_attempt_at = ?, updated_at = ?
                       WHERE id = (SELECT channel_id FROM telegram_sync_job WHERE id = ?)""",
                    (error_code, error_code, scheduled, now, now, job_id),
                )
        return bool(changed)

    def abandon_sync_job(
        self, job_id: str, failure_code: str = "telegram_unreachable",
    ) -> bool:
        """Close a child sync that has used up its retry budget.

        A temporary failure leaves the job ``pending`` with a growing backoff,
        so a proxy that never comes back would keep it alive forever.  Marking
        it failed also releases the per-channel active index.

        The channel itself stays ``retrying`` rather than ``error``: the point
        is to make the outage visible in the job list, not to demand a manual
        re-sync once the egress is back.  A fresh attempt is scheduled a full
        backoff away, and it starts from a clean attempt count.
        """
        now = iso()
        retry_at = iso(utcnow() + timedelta(seconds=TELEGRAM_SYNC_RETRY_DELAYS_SECONDS[-1]))
        with self.conn:
            changed = self.conn.execute(
                """UPDATE telegram_sync_job
                   SET state = 'failed', lease_until = NULL, next_run_at = NULL,
                       failure_code = ?, completed_at = ?, updated_at = ?
                   WHERE id = ? AND state IN ('pending', 'running')""",
                (failure_code, now, now, job_id),
            ).rowcount
            if changed:
                self.conn.execute(
                    """UPDATE telegram_channel
                       SET access_state = 'retrying', last_error_code = 'sync_retrying',
                           last_failure_code = ?, next_retry_at = ?,
                           last_attempt_at = ?, updated_at = ?
                       WHERE id = (SELECT channel_id FROM telegram_sync_job WHERE id = ?)""",
                    (failure_code, retry_at, now, now, job_id),
                )
        return bool(changed)

    def enqueue_due_incremental(self) -> int:
        cutoff = iso(utcnow() - INCREMENTAL_SYNC_INTERVAL)
        rows = self.conn.execute(
            """SELECT id FROM telegram_channel
               WHERE enabled = 1 AND access_state IN ('available', 'retrying')
                 AND (last_synced_at IS NULL OR last_synced_at <= ?)
                 AND (next_retry_at IS NULL OR next_retry_at <= ?)
                 AND NOT EXISTS (
                       SELECT 1 FROM telegram_recent_index_channel recent
                        WHERE recent.channel_id = telegram_channel.id
                          AND recent.state IN ('pending', 'running')
                 )
               ORDER BY COALESCE(last_synced_at, created_at) LIMIT 10""",
            (cutoff, iso()),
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
                      channel.title, channel.trust_score, channel.enabled,
                      channel.consecutive_failures AS channel_failures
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
                    """UPDATE telegram_channel SET title = ?, username = ?,
                       last_attempt_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (live_title, live_username, iso(), iso(), run["channel_id"]),
                )

            since_at = datetime.fromisoformat(run["since_at"])
            cursor = int(run.get("cursor_max_id") or 0)
            newest_message_id = int(run.get("newest_message_id") or 0)
            processed = resources = unique_resources = duplicates = 0
            body_links = entity_links = button_links = unresolved_115 = 0
            oldest_message_at = run.get("oldest_message_at")
            next_cursor = cursor
            reached_cutoff = False
            scanned = 0
            async for message in client.iter_messages(
                entity, limit=RECENT_INDEX_BATCH_SIZE, max_id=cursor or 0,
            ):
                scanned += 1
                await _yield_to_event_loop(scanned)
                if self._is_deleted_message(message):
                    self._mark_explicitly_deleted_message(run["channel_id"], message)
                    continue
                message_date = getattr(message, "date", None)
                if not message_date or message_date < since_at:
                    reached_cutoff = True
                    break
                processed += 1
                message_id = int(message.id)
                newest_message_id = max(newest_message_id, message_id)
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
                references = await self._references_with_fallback_code(
                    client, entity, message, text, extracted,
                )
                message_row_id = self._save_message(run["channel_id"], message, text, len(urls))
                source_url = (
                    f"https://t.me/{live_username}/{message.id}" if live_username else None
                )
                for reference in references:
                    share_url = reference.url
                    share_hash = resource_share_hash(share_url)
                    existed = self.conn.execute(
                        "SELECT id FROM resource_item WHERE share_hash = ?", (share_hash,)
                    ).fetchone()
                    resource_id, origin_id = self.catalog.ingest(
                        "telegram", text[:512] or live_title, share_url,
                        source_key=f"telegram:{run['telegram_id']}:{share_hash}",
                        source_name=live_title, source_url=source_url,
                        access_code=reference.access_code,
                        transfer_type=reference.transfer_type,
                        published_at=message_date.isoformat(),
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
                       newest_message_id = ?,
                       processed_count = processed_count + ?, resource_count = resource_count + ?,
                       unique_resource_count = unique_resource_count + ?, duplicate_count = duplicate_count + ?,
                       body_link_count = body_link_count + ?, entity_link_count = entity_link_count + ?,
                       button_link_count = button_link_count + ?, unresolved_115_count = unresolved_115_count + ?,
                       oldest_message_at = ?, next_run_at = ?, last_error_code = NULL,
                       completed_at = ?, updated_at = ? WHERE id = ?""",
                    (
                        "cancelled" if cancelled else "completed" if completed else "pending", next_cursor,
                        newest_message_id,
                        processed, resources, unique_resources, duplicates,
                        body_links, entity_links, button_links, unresolved_115,
                        oldest_message_at,
                        None if completed or cancelled else iso(utcnow() + timedelta(seconds=RECENT_INDEX_PAGE_DELAY_SECONDS)),
                        iso() if completed or cancelled else None, iso(), run["id"],
                    ),
                )
                if completed:
                    completed_at = iso()
                    self.conn.execute(
                        """UPDATE telegram_channel
                              SET last_message_id = MAX(last_message_id, ?),
                                  last_synced_at = ?, access_state = 'available',
                                  last_error_code = NULL, last_failure_code = NULL,
                                  consecutive_failures = 0, next_retry_at = NULL,
                                  last_success_at = ?, updated_at = ?
                            WHERE id = ?""",
                        (
                            newest_message_id, completed_at, completed_at,
                            completed_at, run["channel_id"],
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
            retry_at = iso(utcnow() + timedelta(seconds=delay))
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = 'pending',
                       next_run_at = ?, last_error_code = 'flood_wait', updated_at = ? WHERE id = ?""",
                    (retry_at, iso(), run["id"]),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET access_state = 'retrying',
                       next_retry_at = ?, last_error_code = 'flood_wait',
                       last_failure_code = 'flood_wait',
                       consecutive_failures = consecutive_failures + 1,
                       last_attempt_at = ?, updated_at = ? WHERE id = ?""",
                    (retry_at, iso(), iso(), run["channel_id"]),
                )
            return self.recent_index_status(parent_job_id)
        except Exception as exc:
            # 这条分支从前只往表里写一个 last_error_code 就完事，日志里一个字都
            # 没有。频道于是安安静静地停在「重试中」，而运行日志翻遍也说不出它
            # 为什么停——``process_one_sync`` 那边的同款失败是有堆栈的，两条路
            # 得一样。文件日志的 formatter 会脱敏。
            logger.exception(
                "Telegram 最近索引分块失败：%s", type(exc).__name__,
            )
            failure_kind, failure_code = self._classify_sync_error(exc)
            failures = int(run.get("channel_failures") or 0) + 1
            delay = TELEGRAM_SYNC_RETRY_DELAYS_SECONDS[
                min(failures - 1, len(TELEGRAM_SYNC_RETRY_DELAYS_SECONDS) - 1)
            ]
            retry_at = iso(utcnow() + timedelta(seconds=delay))
            retrying = failure_kind == "temporary"
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_recent_index_channel SET state = ?, next_run_at = ?,
                       last_error_code = ?, updated_at = ? WHERE id = ?""",
                    (
                        "pending" if retrying else "failed",
                        retry_at if retrying else None,
                        failure_code, iso(), run["id"],
                    ),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET access_state = ?,
                       next_retry_at = ?, last_error_code = ?, last_failure_code = ?,
                       consecutive_failures = ?, last_attempt_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (
                        "retrying" if retrying else "error",
                        retry_at if retrying else None,
                        "sync_retrying" if retrying else failure_code,
                        failure_code, failures, iso(), iso(), run["channel_id"],
                    ),
                )
            if failure_kind == "auth":
                with self.conn:
                    self.conn.execute(
                        """UPDATE telegram_channel SET access_state = 'error',
                           last_error_code = 'session_invalid',
                           last_failure_code = 'session_invalid',
                           next_retry_at = NULL, updated_at = ?
                           WHERE enabled = 1""",
                        (iso(),),
                    )
                self._save_state(status="logged_out", last_error_code="session_invalid")
            return self.recent_index_status(parent_job_id)

    async def process_one_sync(
        self,
        progress: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        job_id: Optional[str] = None,
    ) -> bool:
        now = iso()
        query = """SELECT job.*, channel.channel_id AS telegram_id,
                          channel.username, channel.title, channel.trust_score,
                          channel.last_message_id
                   FROM telegram_sync_job job
                   JOIN telegram_channel channel ON channel.id = job.channel_id
                   WHERE job.state = 'pending'
                     AND (job.next_run_at IS NULL OR job.next_run_at <= ?)
                     AND (job.lease_until IS NULL OR job.lease_until <= ?)"""
        params: List[Any] = [now, now]
        if job_id:
            query += " AND job.id = ?"
            params.append(job_id)
        else:
            query += " ORDER BY job.priority, job.created_at LIMIT 1"
        row = self.conn.execute(query, params).fetchone()
        if not row:
            return False
        job = dict(row)
        with self.conn:
            self.conn.execute(
                """UPDATE telegram_sync_job SET state = 'running',
                   lease_until = ?, updated_at = ? WHERE id = ?""",
                (iso(utcnow() + timedelta(minutes=10)), now, job["id"]),
            )
            self.conn.execute(
                """UPDATE telegram_channel SET last_attempt_at = ?, updated_at = ?
                   WHERE id = ?""",
                (now, now, job["channel_id"]),
            )
        try:
            await self._sync_channel(job, progress, cancel_check)
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_sync_job SET state = 'completed',
                       lease_until = NULL, failure_code = NULL,
                       completed_at = ?, updated_at = ?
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
                       failure_code = 'flood_wait', updated_at = ? WHERE id = ?""",
                    (until, iso(), job["id"]),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET access_state = 'retrying',
                       next_retry_at = ?, last_error_code = 'flood_wait',
                       last_failure_code = 'flood_wait',
                       consecutive_failures = consecutive_failures + 1,
                       updated_at = ? WHERE id = ?""",
                    (until, iso(), job["channel_id"]),
                )
            return True
        except Exception as exc:
            # 带上堆栈。类型名单独一行说明不了任何事——2026-09-05 那个
            # ValueError 就是这么查不下去的。文件日志的 formatter 会脱敏。
            logger.exception(
                "Telegram channel sync failed: %s", type(exc).__name__,
            )
            attempt = int(job.get("attempt_count") or 0) + 1
            failure_kind, failure_code = self._classify_sync_error(exc)
            if failure_kind == "temporary":
                delay = TELEGRAM_SYNC_RETRY_DELAYS_SECONDS[
                    min(attempt - 1, len(TELEGRAM_SYNC_RETRY_DELAYS_SECONDS) - 1)
                ]
                retry_at = iso(utcnow() + timedelta(seconds=delay))
                with self.conn:
                    self.conn.execute(
                        """UPDATE telegram_sync_job SET state = 'pending',
                           lease_until = NULL, next_run_at = ?,
                           attempt_count = ?, failure_code = ?, updated_at = ?
                           WHERE id = ?""",
                        (retry_at, attempt, failure_code, iso(), job["id"]),
                    )
                    self.conn.execute(
                        """UPDATE telegram_channel SET access_state = 'retrying',
                           last_error_code = 'sync_retrying', last_failure_code = ?,
                           next_retry_at = ?, consecutive_failures = ?,
                           updated_at = ? WHERE id = ?""",
                        (failure_code, retry_at, attempt, iso(), job["channel_id"]),
                    )
                return True
            with self.conn:
                self.conn.execute(
                    """UPDATE telegram_sync_job SET state = 'failed', lease_until = NULL,
                       attempt_count = ?, failure_code = ?, updated_at = ? WHERE id = ?""",
                    (attempt, failure_code, iso(), job["id"]),
                )
                self.conn.execute(
                    """UPDATE telegram_channel SET access_state = 'error',
                       last_error_code = ?, last_failure_code = ?,
                       next_retry_at = NULL, consecutive_failures = ?,
                       updated_at = ? WHERE id = ?""",
                    (failure_code, failure_code, attempt, iso(), job["channel_id"]),
                )
            if failure_kind == "auth":
                with self.conn:
                    self.conn.execute(
                        """UPDATE telegram_channel SET access_state = 'error',
                           last_error_code = 'session_invalid',
                           last_failure_code = 'session_invalid',
                           next_retry_at = NULL, updated_at = ?
                           WHERE enabled = 1""",
                        (iso(),),
                    )
                self._save_state(status="logged_out", last_error_code="session_invalid")
            return True

    @staticmethod
    def _telethon_error_types(*names: str) -> tuple[type[BaseException], ...]:
        if telegram_errors is None:
            return ()
        return tuple(
            error_type for name in names
            if isinstance((error_type := getattr(telegram_errors, name, None)), type)
        )

    @classmethod
    def _classify_sync_error(cls, exc: BaseException) -> tuple[str, str]:
        if isinstance(exc, TelegramChannelEntityUnavailable):
            return "channel", exc.code
        if isinstance(exc, TelegramConnectionUnavailable):
            return "temporary", "telegram_connection_error"
        channel_errors = cls._telethon_error_types(
            "ChannelPrivateError", "ChannelInvalidError", "ChatAdminRequiredError",
        )
        auth_errors = cls._telethon_error_types(
            "AuthKeyDuplicatedError", "AuthKeyUnregisteredError", "SessionRevokedError",
            "UserDeactivatedError", "UserDeactivatedBanError",
        )
        if isinstance(exc, ValueError) and str(exc) == "Telegram 用户账号未登录":
            return "auth", "session_invalid"
        temporary_errors = cls._telethon_error_types(
            "ServerError", "RpcCallFailError", "TimedOutError",
            "InterdcCallErrorError", "InterdcCallRichErrorError",
        )
        if channel_errors and isinstance(exc, channel_errors):
            return "channel", "channel_inaccessible"
        if auth_errors and isinstance(exc, auth_errors):
            return "auth", "session_invalid"
        if isinstance(exc, (ConnectionError, TimeoutError, OSError, EOFError)):
            return "temporary", "telegram_connection_error"
        if temporary_errors and isinstance(exc, temporary_errors):
            return "temporary", "telegram_server_error"
        # Unknown errors are deliberately retried with a capped six-hour
        # backoff. Only explicit auth/channel errors may permanently pause.
        return "temporary", f"telegram_{type(exc).__name__.lower()}"

    @classmethod
    def _is_temporary_sync_error(cls, exc: BaseException) -> bool:
        return cls._classify_sync_error(exc)[0] == "temporary"

    async def _sync_channel(
        self,
        job: Dict[str, Any],
        progress: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        # 分开记：取客户端多半是现成的，解频道实体过了 10 分钟缓存就得再问
        # 一次 Telegram。两件事的量级和性质都不一样，合在一起看不出谁在花钱。
        with blocking_span("telegram.client"):
            client = await self._authorized_client()
        with blocking_span("telegram.resolve"):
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
        skipped: List[int] = []
        iterator_options: Dict[str, Any] = {"limit": int(job["limit_count"])}
        # Once a high-water mark exists, read oldest unseen messages first.
        # This advances safely through high-volume channels instead of setting
        # the watermark to the newest page and silently skipping a backlog.
        if job["mode"] == "incremental" and min_id:
            iterator_options.update({"min_id": min_id, "reverse": True})
        scanned = 0
        # 这一轮同步拆成三段各记各的：等 telethon 送下一条、处理这一条、收尾
        # 入库。三个数都是墙上时间，里头既有真正的 await 也可能有卡着不放的
        # 同步块——所以单看谁大说明不了问题，要拿各自的 max 去对 ``loop.lag``
        # 的 max，才说得清那几个半秒的大块落在哪一段。
        handed_over_at = handed_over_cpu = 0.0

        def hand_over() -> None:
            """交还控制权：下一条的「等」从这一刻起算。"""
            nonlocal handed_over_at, handed_over_cpu
            handed_over_at = time.perf_counter()
            handed_over_cpu = time.thread_time()

        hand_over()
        async for message in client.iter_messages(entity, **iterator_options):
            # telethon 按批取回，同一批里的下一条是现成的；花时间的是取下一批
            # 那次——网络往返之外还有整批的解密和解析，后半段是同步的，
            # 而且是这个模块够不着的第三方代码。CPU 时间就是用来分辨这两半的。
            TIMINGS.record("telegram.fetch", time.perf_counter() - handed_over_at)
            TIMINGS.record("telegram.fetch.cpu", time.thread_time() - handed_over_cpu)
            # 数的是扫过几条而不是处理了几条：被跳过的删除消息也要写一次库。
            scanned += 1
            await _yield_to_event_loop(scanned)
            handling_started = time.perf_counter()
            try:
                if self._is_deleted_message(message):
                    self._mark_explicitly_deleted_message(job["channel_id"], message)
                    continue
                if since_at and message.date < since_at:
                    break
                processed += 1
                seen_ids.add(int(message.id))
                max_message_id = max(max_message_id, int(message.id))
                try:
                    resources += await self._index_message(
                        job, client, entity, message, live_title, live_username,
                    )
                except Exception as exc:
                    if not self._is_message_level_error(exc):
                        raise
                    skipped.append(int(message.id))
                    logger.exception(
                        "Indexing Telegram message %s of channel %s failed",
                        message.id, job["channel_id"],
                    )
            finally:
                # 正常走完、continue、break 都从这里交还控制权。
                hand_over()
                TIMINGS.record("telegram.index", handed_over_at - handling_started)
            if processed % 100 == 0:
                if progress:
                    progress(processed)
                if cancel_check and cancel_check():
                    break
                await asyncio.sleep(2)
                # 这 2 秒是给 Telegram 的限速退避，不是在等下一条，别记到
                # ``telegram.fetch`` 头上——一条 2 秒的假样本能把 p95 彻底带偏。
                hand_over()
        with span("telegram.commit"):
            self._commit_sync_result(
                job, seen_ids, max_message_id, processed, resources, skipped,
            )

    def _commit_sync_result(
        self,
        job: Dict[str, Any],
        seen_ids: Set[int],
        max_message_id: int,
        processed: int,
        resources: int,
        skipped: List[int],
    ) -> None:
        """一轮同步的收尾：补记删除、推进水位、写一条同步事件。

        整段是同步 SQLite，没有一个 await——所以它的墙上时间就是它占住事件
        循环的时间，不像上面两段那样需要再分辨。
        """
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
                   last_error_code = NULL, last_failure_code = NULL,
                   consecutive_failures = 0, next_retry_at = NULL,
                   last_success_at = ?, updated_at = ? WHERE id = ?""",
                (max_message_id, iso(), iso(), iso(), job["channel_id"]),
            )
            self.conn.execute(
                """INSERT INTO telegram_sync_event
                   (id, channel_id, kind, status, detail, message_count,
                    resource_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), job["channel_id"], job["mode"],
                    "partial" if skipped else "success",
                    self._skipped_detail(skipped),
                    processed, resources, iso(),
                ),
            )

    async def _index_message(
        self,
        job: Dict[str, Any],
        client: Any,
        entity: Any,
        message: Any,
        live_title: str,
        live_username: Optional[str],
    ) -> int:
        """把一条消息里的分享收进资源库，返回收了几条。

        单独拆出来，是为了让调用方能围着它写一层 try：一条消息解析不了，跳过它
        就行，不该让整个频道的索引停在原地。
        """
        text = str(
            getattr(message, "message", None)
            or getattr(message, "raw_text", None)
            or getattr(message, "text", None)
            or ""
        )
        extracted = self._extract_links(message, text)
        urls = extracted.share_urls
        if not urls:
            return 0
        references = await self._references_with_fallback_code(
            client, entity, message, text, extracted,
        )
        message_row_id = self._save_message(job["channel_id"], message, text, len(urls))
        resources = 0
        for reference in references:
            share_url = reference.url
            source_url = (
                f"https://t.me/{live_username}/{message.id}"
                if live_username else None
            )
            self.catalog.ingest(
                "telegram", text[:512] or live_title, share_url,
                source_key=f"{job['telegram_id']}:{message.id}:{resource_share_hash(share_url)}",
                source_name=live_title, source_url=source_url,
                access_code=reference.access_code,
                transfer_type=reference.transfer_type,
                published_at=message.date.isoformat(),
                trust_score=int(job.get("trust_score") or 50),
                metadata={
                    "telegramMessageId": message_row_id,
                    "multiLinkAmbiguous": len(urls) > 1,
                },
            )
            resources += 1
        return resources

    @classmethod
    def _is_message_level_error(cls, exc: BaseException) -> bool:
        """这是这一条消息的问题，还是整条链路的问题？

        连不上、被限流、会话失效、频道没权限——都是链路的问题，必须原样抛出去交
        给外面那套重试和退避，跳过再多条消息也换不回一个能用的连接。剩下的都算
        这一条消息自己的问题：解析炸了、字段不是预期的形状。跳过它，往下走。

        为什么非得能跳：水位 ``last_message_id`` 只在整轮跑完之后才写，一条消息
        抛异常就整轮作废，下次重试从同一个位置开始，再撞同一条。2026-09-05 一条
        消息就这么把「LEO网盘搜集」钉了二十小时，退避一路涨到六小时上限，界面上
        还写着「Telegram 连接暂时失败」——它明明连上了，还拉回来一百条。
        """
        if isinstance(exc, FloodWaitError):
            return False
        kind, code = cls._classify_sync_error(exc)
        if kind != "temporary":
            return False
        return code not in {"telegram_connection_error", "telegram_server_error"}

    @staticmethod
    def _skipped_detail(skipped: Sequence[int]) -> Optional[str]:
        """跳过要留痕，否则「少了几条」永远没人发现。"""
        if not skipped:
            return None
        preview = "、".join(str(message_id) for message_id in skipped[:5])
        if len(skipped) > 5:
            preview += " 等"
        return f"跳过 {len(skipped)} 条无法索引的消息（{preview}），详情见运行日志"

    async def _channel_entity(self, client: Any, telegram_id: str) -> Any:
        """Reuse one resolved entity per channel for bounded index chunks."""
        if self._entity_client is not client:
            self._channel_entities.clear()
            self._entity_client = client
        cached = self._channel_entities.get(telegram_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        expected = int(telegram_id)
        try:
            entity = await client.get_entity(PeerChannel(expected))
        except ValueError:
            # StringSession restores authorization, not the encountered entity
            # cache. Resolve the saved public name before trying joined dialogs.
            row = self.conn.execute(
                'SELECT username FROM telegram_channel WHERE channel_id=?', (telegram_id,),
            ).fetchone()
            entity = None
            if row and row['username']:
                lookup_errors = (ValueError,) + self._telethon_error_types(
                    'UsernameInvalidError', 'UsernameNotOccupiedError',
                )
                try:
                    entity = await client.get_entity(str(row['username']))
                except lookup_errors:
                    pass
            if entity is None or int(getattr(entity, 'id', 0)) != expected:
                dialogs = await client.get_dialogs(limit=1000)
                entity = next((dialog.entity for dialog in dialogs
                               if int(getattr(dialog.entity, 'id', 0)) == expected), None)
            if entity is None:
                raise TelegramChannelEntityUnavailable(
                    '无法恢复频道访问信息，请检查已保存的用户名或当前账号是否仍可访问该频道'
                ) from None
        if int(getattr(entity, 'id', 0)) != expected:
            raise TelegramChannelEntityUnavailable('频道标识与保存的目标不一致，请重新核对频道')
        self._channel_entities[telegram_id] = (
            time.monotonic() + CHANNEL_ENTITY_CACHE_SECONDS, entity,
        )
        return entity

    # 这几个都只是转调 app.domain。留着壳是因为本模块内有十几处调用点读起来
    # 更顺，而且它们曾经是这里的实现——测试和调用方都还按这个名字找。
    @staticmethod
    def _clean_link_text(value: Any) -> str:
        return clean_link_text(value)

    @classmethod
    def _share_values(cls, value: Any) -> List[str]:
        return [item.url for item in extract_share_references(value, "body")]

    @classmethod
    def _share_references(
        cls, value: Any, carrier: str,
    ) -> List[TelegramShareReference]:
        return extract_share_references(value, carrier)

    @classmethod
    def _resource_references(cls, value: Any, carrier: str) -> List[TelegramShareReference]:
        return extract_resource_references(value, carrier)

    @classmethod
    def _unresolved_115_values(cls, value: Any) -> List[str]:
        return unresolved_115_values(value)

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
        body_references = cls._resource_references(text, "body")
        unresolved = set(cls._unresolved_115_values(text))
        entity_references: List[TelegramShareReference] = []
        button_references: List[TelegramShareReference] = []
        for entity in getattr(message, "entities", None) or []:
            explicit = getattr(entity, "url", None)
            entity_references.extend(cls._resource_references(
                explicit or cls._entity_text(text, entity), "entity"
            ))
            unresolved.update(cls._unresolved_115_values(explicit or cls._entity_text(text, entity)))

        def collect_buttons(value: Any) -> None:
            if isinstance(value, (list, tuple)):
                for nested in value:
                    collect_buttons(nested)
                return
            url = getattr(value, "url", None)
            if url:
                button_references.extend(cls._resource_references(url, "button"))
                unresolved.update(cls._unresolved_115_values(url))

        collect_buttons(getattr(message, "buttons", None) or [])
        all_references = body_references + entity_references + button_references
        # The same URL is commonly exposed once as visible text, once as an
        # entity and once as a button.  Keep one source reference while
        # preferring whichever duplicate carries an access code.
        deduped: Dict[str, TelegramShareReference] = {}
        for reference in all_references:
            key = resource_share_hash(reference.url)
            previous = deduped.get(key)
            if (
                previous is None
                or (reference.access_code and not previous.access_code)
                or (
                    reference.access_code
                    and previous.carrier == "body"
                    and reference.carrier != "body"
                )
            ):
                deduped[key] = reference
        return TelegramLinkExtraction(
            references=list(deduped.values()),
            body_count=len(body_references),
            entity_count=len(entity_references),
            button_count=len(button_references),
            unresolved_115_count=len(unresolved),
        )

    @classmethod
    def _extract_urls(cls, message: Any, text: str) -> List[str]:
        """Compatibility surface for older callers and tests."""
        return cls._extract_links(message, text).share_urls

    @classmethod
    def _extract_access_code(cls, text: str) -> Optional[str]:
        return standalone_access_code(text)

    async def _references_with_fallback_code(
        self, client: Any, entity: Any, message: Any, text: str,
        extracted: TelegramLinkExtraction,
    ) -> List[TelegramShareReference]:
        """Apply body/reply codes only when one share can be identified."""
        references = list(extracted.references)
        if len(references) != 1 or references[0].access_code or references[0].transfer_type != "share":
            return references
        # A generic body/reply code is only safe when the message contains no
        # other provider URL.  Otherwise a Baidu/迅雷/夸克 pwd must never leak
        # into the single 115 reference.
        values = [text]
        for link_entity in getattr(message, "entities", None) or []:
            values.append(
                getattr(link_entity, "url", None)
                or self._entity_text(text, link_entity)
            )
        def collect_button_values(value: Any) -> None:
            if isinstance(value, (list, tuple)):
                for nested in value:
                    collect_button_values(nested)
                return
            button_url = getattr(value, "url", None)
            if button_url:
                values.append(button_url)
        collect_button_values(getattr(message, "buttons", None) or [])
        clean_values = [self._clean_link_text(value) for value in values if value]
        non_115_urls = [
            match.group(0) for clean in clean_values
            for match in URL_BOUNDARY_RE.finditer(clean)
            if not is_115_share(match.group(0), allow_code115=True)
        ]
        if non_115_urls:
            return references
        access_code = self._extract_access_code(text)
        if not access_code and getattr(message, "reply_to_msg_id", None):
            reply = await client.get_messages(entity, ids=message.reply_to_msg_id)
            reply_text = str(getattr(reply, "message", None)
                             or getattr(reply, "raw_text", None)
                             or getattr(reply, "text", None) or "")
            reply_urls = [
                match.group(0) for match in URL_BOUNDARY_RE.finditer(
                    self._clean_link_text(reply_text)
                )
                if not is_115_share(match.group(0), allow_code115=True)
            ]
            if not reply_urls:
                access_code = self._extract_access_code(reply_text)
        if not access_code:
            return references
        return [TelegramShareReference(
            url=references[0].url, access_code=access_code,
            carrier=references[0].carrier,
        )]

    def access_code_backfill_candidates(self) -> Dict[str, Any]:
        """Return only existing Telegram origins whose code is missing.

        The lookup is deliberately local.  It never creates resources and it
        only schedules rows for which the stored Telegram message can be
        mapped back to an accessible channel/message id.
        """
        rows = self.conn.execute(
            """SELECT origin.id AS origin_id, origin.resource_id, item.share_hash,
                      origin.metadata_json, origin.source_key, origin.source_url,
                      item.share_url
                 FROM resource_origin AS origin
                 JOIN resource_item AS item ON item.id = origin.resource_id
                WHERE origin.provider = 'telegram'
                  AND origin.enabled = 1
                  AND NULLIF(TRIM(COALESCE(origin.access_code, '')), '') IS NULL
                ORDER BY origin.first_seen_at, origin.id"""
        ).fetchall()
        items: List[Dict[str, Any]] = []
        for row in rows:
            metadata: Dict[str, Any]
            try:
                value = json.loads(row["metadata_json"] or "{}")
                metadata = value if isinstance(value, dict) else {}
            except (TypeError, ValueError):
                metadata = {}
            message_row_id = str(metadata.get("telegramMessageId") or "").strip()
            message = None
            if message_row_id:
                message = self.conn.execute(
                    """SELECT message.channel_id, message.message_id,
                              channel.channel_id AS telegram_id
                         FROM telegram_message AS message
                         JOIN telegram_channel AS channel ON channel.id = message.channel_id
                        WHERE message.id = ?""",
                    (message_row_id,),
                ).fetchone()
            # A few early rows only retained the Telegram source URL.  Recover
            # their message id locally when possible; never guess from the
            # share hash or query Telegram for a search.
            if not message and row["source_url"]:
                try:
                    bits = [part for part in safe_urlsplit(row["source_url"]).path.split("/") if part]
                    message_id = int(bits[-1]) if bits and bits[-1].isdigit() else 0
                    channel_hint = bits[-2] if len(bits) > 1 else ""
                except (TypeError, ValueError):
                    message_id = 0
                    channel_hint = ""
                if message_id:
                    message = self.conn.execute(
                        """SELECT message.channel_id, message.message_id,
                                  channel.channel_id AS telegram_id
                             FROM telegram_message AS message
                             JOIN telegram_channel AS channel ON channel.id = message.channel_id
                            WHERE message.message_id = ?
                              AND (channel.username = ? OR channel.channel_id = ?)
                            LIMIT 1""",
                        (message_id, channel_hint, channel_hint),
                    ).fetchone()
            if not message:
                continue
            items.append({
                "originId": row["origin_id"],
                "resourceId": row["resource_id"],
                "shareHash": row["share_hash"],
                "shareUrl": row["share_url"],
                "telegramId": str(message["telegram_id"]),
                "messageId": int(message["message_id"]),
            })
        items.sort(key=lambda item: (item["telegramId"], item["messageId"], item["originId"]))
        total = int(len(rows))
        return {
            "missingOrigins": total,
            "recoverableMessages": len(items),
            "items": items,
        }

    def access_code_reconcile_candidates(self) -> Dict[str, Any]:
        """Build a stable list of every readable Telegram origin to recheck.

        Rows are grouped by the original Telegram message so one API read can
        correct several 115 origins from a multi-link post.
        """
        rows = self.conn.execute(
            """SELECT origin.id AS origin_id, origin.resource_id, item.share_hash,
                      item.share_url, origin.metadata_json, origin.source_key,
                      origin.source_url
                 FROM resource_origin origin
                 JOIN resource_item item ON item.id = origin.resource_id
                WHERE origin.provider = 'telegram' AND origin.enabled = 1
                ORDER BY origin.first_seen_at, origin.id"""
        ).fetchall()
        grouped: Dict[tuple[str, int], Dict[str, Any]] = {}
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
                metadata = metadata if isinstance(metadata, dict) else {}
            except (TypeError, ValueError):
                metadata = {}
            message = None
            message_row_id = str(metadata.get("telegramMessageId") or "").strip()
            if message_row_id:
                message = self.conn.execute(
                    """SELECT message.message_id, channel.channel_id AS telegram_id
                         FROM telegram_message message
                         JOIN telegram_channel channel ON channel.id = message.channel_id
                        WHERE message.id = ?""",
                    (message_row_id,),
                ).fetchone()
            if not message and row["source_url"]:
                parts = [part for part in safe_urlsplit(row["source_url"]).path.split("/") if part]
                message_id = int(parts[-1]) if parts and parts[-1].isdigit() else 0
                hint = parts[-2] if len(parts) > 1 else ""
                if message_id:
                    message = self.conn.execute(
                        """SELECT message.message_id, channel.channel_id AS telegram_id
                             FROM telegram_message message
                             JOIN telegram_channel channel ON channel.id = message.channel_id
                            WHERE message.message_id = ?
                              AND (channel.username = ? OR channel.channel_id = ?)
                            LIMIT 1""",
                        (message_id, hint, hint),
                    ).fetchone()
            if not message:
                continue
            key = (str(message["telegram_id"]), int(message["message_id"]))
            group = grouped.setdefault(key, {
                "telegramId": key[0], "messageId": key[1], "origins": []
            })
            group["origins"].append({
                "originId": row["origin_id"], "resourceId": row["resource_id"],
                "shareHash": row["share_hash"], "shareUrl": row["share_url"],
            })
        items = sorted(grouped.values(), key=lambda item: (item["telegramId"], item["messageId"]))
        return {
            "originCount": len(rows), "messageCount": len(items), "items": items,
        }

    def access_code_reconcile_status(self) -> Dict[str, Any]:
        current = self.conn.execute(
            """SELECT id, state, stage, metadata_json, created_at, updated_at,
                      completed_at, failure_code
                 FROM job_run WHERE kind = 'telegram_access_code_reconcile'
                ORDER BY created_at DESC LIMIT 1"""
        ).fetchone()
        candidates = self.access_code_reconcile_candidates()
        if not current:
            return {
                "jobId": None, "state": "idle",
                "originCount": candidates["originCount"],
                "messageCount": candidates["messageCount"],
                "processed": 0, "corrected": 0, "cleared": 0,
                "review": 0, "unavailable": 0, "failed": 0,
            }
        try:
            metadata = json.loads(current["metadata_json"] or "{}")
            metadata = metadata if isinstance(metadata, dict) else {}
        except (TypeError, ValueError):
            metadata = {}
        return {
            "jobId": current["id"], "state": current["state"],
            "stage": current["stage"], "createdAt": current["created_at"],
            "updatedAt": current["updated_at"], "completedAt": current["completed_at"],
            "failureCode": current["failure_code"],
            "originCount": int(metadata.get("originCount") or candidates["originCount"]),
            "messageCount": int(metadata.get("messageCount") or candidates["messageCount"]),
            "processed": int(metadata.get("processed") or 0),
            "corrected": int(metadata.get("corrected") or 0),
            "cleared": int(metadata.get("cleared") or 0),
            "review": int(metadata.get("review") or 0),
            "unavailable": int(metadata.get("unavailable") or 0),
            "failed": int(metadata.get("failed") or 0),
        }

    def access_code_backfill_status(self) -> Dict[str, Any]:
        current = self.conn.execute(
            """SELECT id, state, stage, metadata_json, created_at, updated_at,
                      completed_at, failure_code, failure_detail
                 FROM job_run WHERE kind = 'telegram_access_code_backfill'
                ORDER BY created_at DESC LIMIT 1"""
        ).fetchone()
        candidates = self.access_code_backfill_candidates()
        if not current:
            return {
                "jobId": None, "state": "idle",
                "missingOrigins": candidates["missingOrigins"],
                "recoverableMessages": candidates["recoverableMessages"],
                "processed": 0, "recovered": 0, "noCode": 0,
                "unavailable": 0, "failed": 0,
            }
        metadata = {}
        try:
            parsed = json.loads(current["metadata_json"] or "{}")
            metadata = parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            pass
        return {
            "jobId": current["id"], "state": current["state"],
            "stage": current["stage"], "createdAt": current["created_at"],
            "updatedAt": current["updated_at"], "completedAt": current["completed_at"],
            "failureCode": current["failure_code"],
            "missingOrigins": int(metadata.get("missingOrigins") or candidates["missingOrigins"]),
            "recoverableMessages": int(metadata.get("recoverableMessages") or candidates["recoverableMessages"]),
            "processed": int(metadata.get("processed") or 0),
            "recovered": int(metadata.get("recovered") or 0),
            "noCode": int(metadata.get("noCode") or 0),
            "unavailable": int(metadata.get("unavailable") or 0),
            "failed": int(metadata.get("failed") or 0),
        }

    async def process_access_code_backfill(
        self,
        items: List[Dict[str, Any]],
        cursor: int,
        checkpoint: Callable[[int, Dict[str, int]], None],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Read existing messages in bounded batches and fill missing codes."""
        stats = {"processed": 0, "recovered": 0, "noCode": 0,
                 "unavailable": 0, "failed": 0}
        total = len(items)
        try:
            client = await self._authorized_client()
            while cursor < total:
                if cancel_check and cancel_check():
                    return {"state": "cancelled", "cursor": cursor, **stats}
                batch = items[cursor:cursor + RECENT_INDEX_BATCH_SIZE]
                groups: Dict[str, List[Dict[str, Any]]] = {}
                for item in batch:
                    groups.setdefault(str(item["telegramId"]), []).append(item)
                for telegram_id, group in groups.items():
                    entity = await self._channel_entity(client, telegram_id)
                    message_ids = [int(item["messageId"]) for item in group]
                    fetched = await client.get_messages(entity, ids=message_ids)
                    if not isinstance(fetched, (list, tuple)):
                        fetched = [fetched] if fetched is not None else []
                    by_id = {
                        int(message.id): message
                        for message in fetched if getattr(message, "id", None) is not None
                    }
                    scanned = 0
                    for item in group:
                        scanned += 1
                        await _yield_to_event_loop(scanned)
                        message = by_id.get(int(item["messageId"]))
                        stats["processed"] += 1
                        if not message or self._is_deleted_message(message):
                            stats["unavailable"] += 1
                            continue
                        text = str(
                            getattr(message, "message", None)
                            or getattr(message, "raw_text", None)
                            or getattr(message, "text", None)
                            or ""
                        )
                        extracted = self._extract_links(message, text)
                        references = await self._references_with_fallback_code(
                            client, entity, message, text, extracted,
                        )
                        target_hash = str(item["shareHash"])
                        match = next(
                            (reference for reference in references
                             if resource_share_hash(reference.url) == target_hash
                             and reference.access_code),
                            None,
                        )
                        if match and self.catalog.update_origin_access_code(
                            str(item["originId"]), str(match.access_code), match.url,
                        ):
                            stats["recovered"] += 1
                        else:
                            stats["noCode"] += 1
                cursor += len(batch)
                checkpoint(cursor, stats)
                if cursor < total:
                    await asyncio.sleep(RECENT_INDEX_PAGE_DELAY_SECONDS)
            return {"state": "completed", "cursor": cursor, **stats}
        except ValueError as exc:
            if str(exc) == "Telegram 用户账号未登录":
                return {"state": "waiting_user", "errorCode": "telegram_not_authorized",
                        "cursor": cursor, **stats}
            raise

    async def process_access_code_reconcile(
        self,
        items: List[Dict[str, Any]],
        cursor: int,
        checkpoint: Callable[[int, Dict[str, int]], None],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Re-read existing messages and isolate each provider's code.

        A message is fetched once even when it contains several 115 origins.
        We never create a resource here; the operation only updates rows that
        were already present when the job was created.
        """
        stats = {
            "processed": 0, "corrected": 0, "cleared": 0, "review": 0,
            "unavailable": 0, "failed": 0,
        }
        try:
            client = await self._authorized_client()
            while cursor < len(items):
                if cancel_check and cancel_check():
                    return {"state": "cancelled", "cursor": cursor, **stats}
                batch = items[cursor:cursor + RECENT_INDEX_BATCH_SIZE]
                for item in batch:
                    if cancel_check and cancel_check():
                        return {"state": "cancelled", "cursor": cursor, **stats}
                    telegram_id = str(item["telegramId"])
                    entity = await self._channel_entity(client, telegram_id)
                    fetched = await client.get_messages(entity, ids=int(item["messageId"]))
                    message = fetched[0] if isinstance(fetched, (list, tuple)) and fetched else fetched
                    if not message or self._is_deleted_message(message):
                        for origin in item.get("origins") or []:
                            self.catalog.mark_origin_access_code_review(
                                str(origin["originId"]), "source_unavailable"
                            )
                            stats["unavailable"] += 1
                        stats["processed"] += 1
                        continue
                    text = str(
                        getattr(message, "message", None)
                        or getattr(message, "raw_text", None)
                        or getattr(message, "text", None) or ""
                    )
                    extracted = self._extract_links(message, text)
                    references = await self._references_with_fallback_code(
                        client, entity, message, text, extracted,
                    )
                    by_hash = {
                        resource_share_hash(reference.url): reference
                        for reference in references
                    }
                    for origin in item.get("origins") or []:
                        reference = by_hash.get(str(origin["shareHash"]))
                        if reference and reference.access_code:
                            if self.catalog.set_origin_access_code_state(
                                str(origin["originId"]), str(reference.access_code),
                                "configured", reference.url,
                            ):
                                stats["corrected"] += 1
                        else:
                            self.catalog.set_origin_access_code_state(
                                str(origin["originId"]), None, "needs_review",
                                str(origin.get("shareUrl") or ""),
                            )
                            stats["cleared"] += 1
                            stats["review"] += 1
                    stats["processed"] += 1
                cursor += len(batch)
                checkpoint(cursor, stats)
                if cursor < len(items):
                    await asyncio.sleep(RECENT_INDEX_PAGE_DELAY_SECONDS)
            return {"state": "completed", "cursor": cursor, **stats}
        except ValueError as exc:
            if str(exc) == "Telegram 用户账号未登录":
                return {"state": "waiting_user", "errorCode": "telegram_not_authorized",
                        "cursor": cursor, **stats}
            raise
        except Exception as exc:
            kind, code = self._classify_sync_error(exc)
            if kind == "auth":
                return {"state": "waiting_user", "errorCode": code,
                        "cursor": cursor, **stats}
            if kind == "temporary":
                delay = getattr(exc, "seconds", None)
                try:
                    delay_seconds = max(5, int(delay)) if delay is not None else 300
                except (TypeError, ValueError):
                    delay_seconds = 300
                return {
                    "state": "waiting_retry", "errorCode": code,
                    "nextRunAt": iso(utcnow() + timedelta(seconds=delay_seconds)),
                    "cursor": cursor, **stats,
                }
            stats["failed"] += 1
            raise

    def _save_message(self, channel_id: str, message: Any, text: str, count: int) -> str:
        row = self.conn.execute(
            "SELECT id FROM telegram_message WHERE channel_id = ? AND message_id = ?",
            (channel_id, int(message.id)),
        ).fetchone()
        record_id = row["id"] if row else str(uuid.uuid4())
        now = iso()
        excerpt = re.sub(ACCESS_CODE_RE, lambda m: m.group(0).replace(m.group(1), "****"), text)
        excerpt = URL_ACCESS_RE.sub(r"\1[REDACTED]", excerpt)
        excerpt = redact_sensitive(excerpt)[:4096]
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

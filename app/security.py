import base64
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from fastapi import HTTPException, Request, Response, status

from app.console_account import (Account, account_connection, current_account, digest_token, make_verifier, sync_player_tag, valid_username)
from app.config import AppPaths, env_setting


SESSION_COOKIE = "automedia_session"
_SESSION_KEY_LOCK = threading.Lock()
SESSION_TTL_SECONDS = 24 * 60 * 60
REMEMBER_TTL_SECONDS = 30 * SESSION_TTL_SECONDS
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
AUTHORIZATION_PATTERN = re.compile(
    r"(?i)(authorization)[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|basic)\s+)?[^\"'\s,;]+"
)
SENSITIVE_PATTERN = re.compile(
    r"(?i)[\"']?(authorization|cookie|token|access[_-]?token|access[_-]?code|passcode|api[_-]?key|secret|password|uid|cid|seid|kid|sig(?:n)?|api_hash|automedia_session|receive[_-]?code|pick[_-]?code)[\"']?\s*[:=]\s*[\"']?([^\"'\s,;&]+)"
)
# 分享码写在路径里，不是 ``key=value``，上面那条正则看不见它。日志里出现整条
# 115 链接的场合不少——外部返回、异常消息——而一个分享码落了盘，就等于把这份
# 分享发出去了。留着 ``/s/`` 这段是为了一眼看出它是什么，码本身不留。
SHARE_PATH_PATTERN = re.compile(r"(?i)(/s/)[^?#\s\"']+")


def redact_sensitive(value: Any) -> str:
    redacted = AUTHORIZATION_PATTERN.sub(r"\1=[REDACTED]", str(value))
    redacted = SENSITIVE_PATTERN.sub(r"\1=[REDACTED]", redacted)
    redacted = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[REDACTED]@", redacted)
    redacted = SHARE_PATH_PATTERN.sub(r"\1***", redacted)
    return re.sub(r"(?i)bot\d+:[^/\s]+", "bot[REDACTED]", redacted)


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


class LoginRateLimiter:
    def __init__(self, limit: int = 5, window_seconds: int = 300):
        self.limit = limit
        self.window_seconds = window_seconds
        self._attempts: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._active: set[str] = set()

    def _prune(self, key: str, now: float) -> Deque[float]:
        if key not in self._attempts and len(self._attempts) >= 4096:
            expired = [
                k for k, v in self._attempts.items()
                if not v or now - v[-1] >= self.window_seconds
            ]
            for k in expired:
                del self._attempts[k]
            if len(self._attempts) >= 4096:
                key = "<overflow>"
        attempts = self._attempts[key]
        while attempts and now - attempts[0] >= self.window_seconds:
            attempts.popleft()
        return attempts

    def check(self, key: str) -> None:
        with self._lock:
            attempts = self._prune(key, time.monotonic())
            if len(attempts) >= self.limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="登录尝试过多，请稍后重试",
                )

    @contextmanager
    def attempt(self, key: str):
        # KDF is deliberately expensive. Reserve one in-flight check per peer
        # before work starts; cap global work across the console and player.
        with self._lock:
            if key in self._active or len(self._active) >= 4 or len(self._prune(key, time.monotonic())) >= self.limit:
                raise HTTPException(429, "登录尝试过多，请稍后重试")
            self._active.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._active.discard(key)

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            attempts = self._prune(key, now)
            if len(attempts) < self.limit:
                attempts.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)


class SecurityManager:
    def __init__(self):
        self.rate_limiter = LoginRateLimiter()
        self.cookie_secure = env_setting("COOKIE_SECURE", "false").lower() in {
            "1", "true", "yes", "on"
        }
        self._session_key: Optional[bytes] = None

    @property
    def username(self) -> str:
        return current_account().name

    def validate_configuration(self) -> None:
        account = current_account()
        if not valid_username(account.name):
            raise RuntimeError("AUTOMEDIA_ADMIN_USERNAME must be a non-empty username usable in a URL path")
        if not account.revision and len(account.verifier) < 12:
            raise RuntimeError(
                "AUTOMEDIA_ADMIN_PASSWORD is required and must contain at least 12 characters"
            )
        self._ensure_session_key()

    def _ensure_session_key(self) -> bytes:
        with _SESSION_KEY_LOCK:
            if self._session_key is not None:
                return self._session_key
            AppPaths.ensure()
            path: Path = AppPaths.SESSION_KEY
            if path.exists():
                key = path.read_bytes()
                if len(key) < 32:
                    raise RuntimeError("Invalid session signing key")
            else:
                key = secrets.token_bytes(32)
                tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(key)
                        handle.flush()
                        os.fsync(handle.fileno())
                    try:
                        os.link(tmp_path, path)
                    except FileExistsError:
                        key = path.read_bytes()
                        if len(key) < 32:
                            raise RuntimeError("Invalid session signing key") from None
                    except OSError:
                        os.replace(tmp_path, path)
                finally:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            try:
                path.chmod(0o600)
            except OSError:
                pass
            self._session_key = key
            return key

    def verified_account(self, username: str, password: str) -> Optional[Account]:
        account = current_account()
        good_name = hmac.compare_digest(username.encode(), account.name.encode())
        good_password = account.matches(password)
        return account if good_name and good_password else None

    def verify_credentials(self, username: str, password: str) -> bool:
        return self.verified_account(username, password) is not None

    def _account_key(self, purpose: bytes, account: Optional[Account] = None) -> bytes:
        return hmac.digest(self._ensure_session_key(), purpose + b"\0" + (account or current_account()).identity(), "sha256")

    def manual_wash_preview_key(self) -> bytes:
        return self._account_key(b"automedia-manual-wash")

    def player_credential_tag(self, account: Optional[Account] = None) -> str:
        return self._account_key(b"automedia-player", account).hex()

    def _signature(self, encoded: str, account: Account, modern: bool) -> str:
        purpose = b"automedia-console-v2" if modern else b"automedia-admin-session"
        return _b64encode(hmac.digest(self._account_key(purpose, account), encoded.encode("ascii"), "sha256"))

    def create_session(self, remember: bool = False, account: Optional[Account] = None) -> tuple[str, str]:
        # Signing against the same snapshot that verified the password means a racing
        # credential update can only make this cookie stale, never authorize a new identity.
        csrf = secrets.token_urlsafe(32)
        ttl = REMEMBER_TTL_SECONDS if remember else SESSION_TTL_SECONDS
        payload = {"exp": int(time.time()) + ttl, "csrf": csrf}
        encoded = _b64encode(json.dumps(payload, separators=(",", ":")).encode())
        return f"v2.{encoded}.{self._signature(encoded, account or current_account(), True)}", csrf

    def _verify(self, token: str, conn, account: Account) -> Optional[Dict[str, Any]]:
        modern = token.startswith("v2.")
        body = token[3:] if modern else token
        if "." not in body or (not modern and account.revision):
            return None
        encoded, signature = body.rsplit(".", 1)
        if not hmac.compare_digest(signature, self._signature(encoded, account, modern)):
            return None
        try:
            payload = json.loads(_b64decode(encoded))
            if int(payload.get("exp", 0)) <= int(time.time()) or not payload.get("csrf"):
                return None
        except (ValueError, TypeError):
            return None
        if conn.execute("SELECT 1 FROM console_logout WHERE token_hash=?", (digest_token(token),)).fetchone():
            return None
        return payload

    def verify_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token or len(token) > 2048 or not token.isascii():
            return None
        try:
            with account_connection() as conn:
                conn.execute("BEGIN")
                return self._verify(token, conn, Account.read(conn))
        except sqlite3.Error:
            raise HTTPException(503, "暂时无法核对登录状态，请稍后重试") from None

    def change_account(self, token: str, password: str, name: str, new_password: Optional[str]) -> None:
        account = current_account()
        if not account.matches(password):
            raise HTTPException(403, "当前密码不正确")
        if not valid_username(name) or (name != account.name and len(name) > 64):
            raise HTTPException(422, "用户名不能包含路径符号或控制字符，且不能超过 64 个字符")
        if new_password is not None and not 12 <= len(new_password) <= 256:
            raise HTTPException(422, "新密码需要 12 至 256 个字符")
        password_changed = new_password is not None and not hmac.compare_digest(password.encode(), new_password.encode())
        if not password_changed and name == account.name:
            raise HTTPException(422, "用户名和密码均未修改")
        verifier = (make_verifier(new_password) if password_changed and new_password is not None else
                    account.verifier if account.revision else make_verifier(password))
        with account_connection(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = Account.read(conn)
            if latest != account or not self._verify(token, conn, latest):
                raise HTTPException(409, "账号或会话已变更，请重新登录")
            revision = secrets.token_hex(32)
            conn.execute("""UPDATE console_account SET username=?,password_verifier=?,revision=? WHERE id=1""", (name, verifier, revision))
            sync_player_tag(conn, self.player_credential_tag(Account(name, revision, verifier)))
            # All old cookies, player tags and wash offers are now invalid without
            # changing the separate STRM signing key or the user's media.
            conn.execute("DELETE FROM console_logout")

    def _secure(self, request: Request) -> bool:
        # request.url.scheme comes from ASGI; do not consult arbitrary forwarded headers.
        return self.cookie_secure or request.url.scheme == "https"

    def set_session_cookie(self, response: Response, token: str, request: Request, remember: bool = False) -> None:
        response.set_cookie(
            SESSION_COOKIE, token, max_age=REMEMBER_TTL_SECONDS if remember else None,
            httponly=True, secure=self._secure(request), samesite="strict", path="/",
        )

    def clear_session_cookie(self, response: Response, request: Request) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=self._secure(request),
                               httponly=True, samesite="strict")

    def authenticate_request(self, request: Request) -> Optional[Dict[str, Any]]:
        return self.verify_session(request.cookies.get(SESSION_COOKIE))

    @staticmethod
    def client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    @staticmethod
    def check_csrf(request: Request, session: Dict[str, Any]) -> bool:
        provided = request.headers.get("X-CSRF-Token", "")
        return (
            bool(provided) and provided.isascii()
            and hmac.compare_digest(provided, str(session["csrf"]))
        )


def apply_security_headers(response: Response) -> None:
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://image.tmdb.org https://qrcodeapi.115.com; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

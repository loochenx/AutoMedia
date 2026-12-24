import base64
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from fastapi import HTTPException, Request, Response, status

from app.config import AppPaths, env_setting


SESSION_COOKIE = "automedia_session"
SESSION_TTL_SECONDS = 24 * 60 * 60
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

    def _prune(self, key: str, now: float) -> Deque[float]:
        if key not in self._attempts and len(self._attempts) >= 4096:
            # Use a shared bucket while all tracked clients are still active.
            oldest = next(iter(self._attempts))
            if not self._attempts[oldest] or now - self._attempts[oldest][-1] >= self.window_seconds:
                del self._attempts[oldest]
            else:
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
        return env_setting("ADMIN_USERNAME", "automedia").strip()

    @property
    def admin_password(self) -> str:
        return env_setting("ADMIN_PASSWORD")

    def validate_configuration(self) -> None:
        if not self.username or self.username in {".", ".."} or any(c in self.username for c in "/?#\\") or not self.username.isprintable():
            raise RuntimeError("AUTOMEDIA_ADMIN_USERNAME must be a non-empty username usable in a URL path")
        if len(self.admin_password) < 12:
            raise RuntimeError(
                "AUTOMEDIA_ADMIN_PASSWORD is required and must contain at least 12 characters"
            )
        self._ensure_session_key()

    def _ensure_session_key(self) -> bytes:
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
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            path.chmod(0o600)
        except OSError:
            pass
        self._session_key = key
        return key

    def verify_password(self, candidate: str) -> bool:
        return hmac.compare_digest(
            candidate.encode("utf-8"), self.admin_password.encode("utf-8")
        )

    def verify_credentials(self, username: str, password: str) -> bool:
        valid_name = hmac.compare_digest(username.encode(), self.username.encode())
        valid_password = self.verify_password(password)
        return valid_name and valid_password

    def _account_key(self, purpose: bytes) -> bytes:
        identity = json.dumps([self.username, self.admin_password], ensure_ascii=False).encode()
        return hmac.digest(self._ensure_session_key(), purpose + b"\0" + identity, "sha256")

    def manual_wash_preview_key(self) -> bytes:
        """Domain-separated, revocable signature for read-only wash offers."""
        return self._account_key(b"automedia-manual-wash")

    def player_credential_tag(self) -> str:
        """Bind revocable player sessions to this instance and current password."""
        return self._account_key(b"automedia-player").hex()

    def _admin_signature(self, encoded: str) -> str:
        key = self._account_key(b"automedia-admin-session")
        return _b64encode(hmac.digest(key, encoded.encode("ascii"), "sha256"))

    def create_session(self) -> tuple[str, str]:
        csrf_token = secrets.token_urlsafe(32)
        payload = {
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
            "csrf": csrf_token,
        }
        encoded = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signature = self._admin_signature(encoded)
        return f"{encoded}.{signature}", csrf_token

    def verify_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token or not token.isascii():
            return None
        encoded, signature = token.rsplit(".", 1)
        expected = self._admin_signature(encoded)
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            payload = json.loads(_b64decode(encoded))
            if int(payload.get("exp", 0)) <= int(time.time()):
                return None
            if not payload.get("csrf"):
                return None
            return payload
        except (ValueError, TypeError, json.JSONDecodeError):
            return None

    def set_session_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=self.cookie_secure,
            samesite="strict",
            path="/",
        )

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=self.cookie_secure, samesite="strict")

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

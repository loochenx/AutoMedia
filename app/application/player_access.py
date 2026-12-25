"""Revocable player credentials are never valid management sessions."""

import hashlib
import hmac
import secrets
import sqlite3
import time

from fastapi import HTTPException, Request

from app.console_account import Account, sync_player_tag
from app.transactions import repository_write
from app.config import env_setting
from app.security import SecurityManager


PLAYER_NAME = "AutoMedia"
PLAYER_TOKEN_TTL = 30 * 24 * 60 * 60


class PlayerAccess:
    def __init__(self, conn: sqlite3.Connection, security: SecurityManager):
        self.conn = conn
        self.security = security

    def settings(self) -> dict:
        row = self.conn.execute("SELECT * FROM player_subscription_settings WHERE id=1").fetchone()
        return {"name": PLAYER_NAME, "username": self.security.username,
                "enabled": bool(row["enabled"]), "allowRemove": bool(row["allow_remove"]),
                "tokenLifetimeDays": 30}

    def configure(self, enabled: bool, allow_remove: bool) -> dict:
        with self.conn:
            self.conn.execute(
                "UPDATE player_subscription_settings SET enabled=?,allow_remove=? WHERE id=1",
                (int(enabled), int(enabled and allow_remove)),
            )
            if not enabled:
                self.conn.execute("UPDATE player_session SET revoked_at=? WHERE revoked_at IS NULL", (int(time.time()),))
        return self.settings()

    def require_enabled(self) -> None:
        if env_setting("PLAYER_SUBSCRIPTIONS_HOLD").lower() in {"1", "true", "yes"}:
            raise HTTPException(503, "播放器订阅维护中")
        if not self.settings()["enabled"]:
            raise HTTPException(401, "播放器订阅未启用")

    def sync_credentials(self) -> str:
        def tag_from_db():
            return self.security.player_credential_tag(Account.read(self.conn))

        tag = tag_from_db()
        if self.conn.execute("SELECT credential_tag FROM player_subscription_settings WHERE id=1").fetchone()[0] == tag:
            return tag  # Usual case: no write or reserved lock.
        with repository_write(self.conn):
            # A password change may have committed since the first read. Never
            # persist the stale snapshot over a newer login's generation.
            current = tag_from_db()
            sync_player_tag(self.conn, current)
            return current

    def login(self, request: Request, username: object, password: object) -> dict:
        self.require_enabled()
        key = self.security.client_key(request)
        with self.security.rate_limiter.attempt(key):
            account = (self.security.verified_account(username, password)
                       if isinstance(username, str) and isinstance(password, str) else None)
            if not account:
                self.security.rate_limiter.record_failure(key)
                raise HTTPException(401, "用户名或密码错误")
        token = "ma-player-" + secrets.token_urlsafe(32)
        now = int(time.time())
        tag = self.sync_credentials()
        if tag != self.security.player_credential_tag(account):
            raise HTTPException(401, "播放器登录配置已变化，请重新登录")
        with self.conn:
            issued = self.conn.execute(
                """INSERT INTO player_session
                   SELECT ?,credential_tag,?,?,NULL FROM player_subscription_settings
                   WHERE id=1 AND enabled=1 AND credential_tag=?""",
                (hashlib.sha256(token.encode()).hexdigest(), now, now + PLAYER_TOKEN_TTL, tag),
            )
            if not issued.rowcount:
                raise HTTPException(401, "播放器登录配置已变化，请重新登录")
        self.security.rate_limiter.reset(key)
        return {"access_token": token, "token_type": "bearer", "expires_in": PLAYER_TOKEN_TTL}

    def authenticate(self, request: Request) -> None:
        self.require_enabled()
        tag = self.sync_credentials()
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.casefold() != "bearer" or not token.startswith("ma-player-") or len(token) != 53:
            raise HTTPException(401, "请登录订阅服务器")
        row = self.conn.execute(
            "SELECT * FROM player_session WHERE token_sha256=?",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
        if (not row or row["revoked_at"] is not None or row["expires_at"] <= int(time.time())
                or not hmac.compare_digest(row["credential_tag"], tag)):
            raise HTTPException(401, "订阅登录已失效")

    def revoke_all(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE player_session SET revoked_at=? WHERE revoked_at IS NULL", (int(time.time()),))

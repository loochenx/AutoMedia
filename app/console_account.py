"""Single administrator: deployment bootstrap, then an explicit database-managed override."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field

from app.config import AppPaths, env_setting

ROUNDS = 600_000


@contextmanager
def account_connection(*, write: bool = False):
    # Do not create an empty database or treat a missing/corrupt table as a bootstrap.
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(AppPaths.DB.resolve().as_uri() + f"?mode={mode}", uri=True,
                                 timeout=5)) as conn:
        with conn:
            yield conn


def valid_username(value: str) -> bool:
    return (bool(value) and value == value.strip() and value not in {".", ".."}
            and value.isprintable() and not any(c in value for c in "/?#\\"))


def make_verifier(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ROUNDS)
    return f"pbkdf2-sha256${ROUNDS}${salt.hex()}${digest.hex()}"


@dataclass(frozen=True)
class Account:
    name: str
    revision: str
    verifier: str = field(repr=False)

    @classmethod
    def read(cls, conn: sqlite3.Connection):
        row = conn.execute("SELECT username,revision,password_verifier FROM console_account WHERE id=1").fetchone()
        # Only the explicitly seeded bootstrap state accepts deployment
        # credentials. A missing/damaged managed row must never resurrect them.
        if row is not None and tuple(row) == ("", "", ""):
            return cls(env_setting("ADMIN_USERNAME", "automedia").strip(), "", env_setting("ADMIN_PASSWORD"))
        if row is None:
            raise RuntimeError("账号记录缺失，请检查持久卷备份")
        name, revision, verifier = row
        if (not isinstance(name, str) or not valid_username(name) or not isinstance(revision, str)
                or not re.fullmatch(r"[0-9a-f]{64}", revision) or not isinstance(verifier, str)
                or not re.fullmatch(rf"pbkdf2-sha256\${ROUNDS}\$[0-9a-f]{{32}}\$[0-9a-f]{{64}}", verifier)):
            raise RuntimeError("账号记录无效，请检查持久卷备份")
        return cls(*row)

    def matches(self, password: str) -> bool:
        if not self.revision:
            return len(self.verifier) >= 12 and valid_username(self.name) and hmac.compare_digest(self.verifier.encode(), password.encode())
        algorithm, iterations, salt, expected = self.verifier.split("$")
        if algorithm != "pbkdf2-sha256" or iterations != str(ROUNDS):
            raise RuntimeError("不支持的账号校验格式")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ROUNDS)
        return hmac.compare_digest(digest, bytes.fromhex(expected))

    def identity(self) -> bytes:
        if self.revision:
            return b"managed\0" + self.revision.encode()
        # Preserve legacy player tags, wash offers and unexpired legacy browser cookies.
        return json.dumps([self.name, self.verifier], ensure_ascii=False).encode()


def current_account() -> Account:
    with account_connection() as conn:
        return Account.read(conn)


def digest_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def revoke(token: str, expires: int):
    with account_connection(write=True) as conn:
        conn.execute("DELETE FROM console_logout WHERE expires <= ?", (int(time.time()),))
        conn.execute("INSERT OR IGNORE INTO console_logout(token_hash, expires) VALUES (?,?)",
                     (digest_token(token), expires))


def sync_player_tag(conn: sqlite3.Connection, tag: str) -> None:
    """Caller holds the same database write transaction as the account snapshot."""
    changed = conn.execute(
        "UPDATE player_subscription_settings SET credential_tag=? WHERE id=1 AND credential_tag IS NOT ?",
        (tag, tag),
    )
    if changed.rowcount:
        conn.execute("UPDATE player_session SET revoked_at=? WHERE revoked_at IS NULL", (int(time.time()),))

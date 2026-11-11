"""Construction and verification of the playback URLs written into .strm files.

``/redirect`` is a public, unauthenticated endpoint: whoever reaches it with a
valid ``path``/``pickcode`` pair gets a signed 115 download link.  That is
tolerable on a LAN but not once the service sits behind a public domain, so
every generated URL carries an HMAC over the parameters that select the file.
The signature deliberately has **no expiry** — a .strm file is a long-lived
asset on the NAS, and an expiring URL would have to be rewritten constantly.
It stops forgery, not replay of a leaked URL.
"""

import hmac
import os
import logging
import tempfile
import secrets
import stat
from typing import Optional, Tuple
from pathlib import Path
from urllib.parse import parse_qs, quote

from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.domain import safe_urlsplit

logger = logging.getLogger("strm")

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

_signing_key: Optional[bytes] = None
_signing_key_path: Optional[Path] = None


class SigningKeyUnavailable(RuntimeError):
    """An installation key must be restored rather than silently rotated."""


def is_loopback_base_url(base_url: str) -> bool:
    """Report whether ``base_url`` is only reachable from the NAS itself.

    A player is rarely the machine that runs this service, so a loopback
    redirect address produces .strm files that nothing else can open.
    """
    host = (safe_urlsplit(base_url.strip()).hostname or "").strip().lower()
    return host in LOOPBACK_HOSTS


def signing_key() -> bytes:
    """Load an existing key. Only installation bootstrap may create one."""
    global _signing_key, _signing_key_path
    path = AppPaths.STRM_KEY.absolute()
    if _signing_key is not None and _signing_key_path == path:
        return _signing_key
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise SigningKeyUnavailable("STRM 签名密钥必须是普通文件，请恢复原密钥")
            key = handle.read(4097)
            if not 32 <= len(key) <= 4096:
                raise SigningKeyUnavailable("STRM 签名密钥无效，请恢复原密钥")
            os.fchmod(handle.fileno(), 0o600)
    except OSError:
        raise SigningKeyUnavailable("STRM 签名密钥不可用，请恢复原密钥") from None
    _signing_key = key
    _signing_key_path = path
    return key


def initialize_signing_key() -> bytes:
    """Publish a complete private key once, without replacing an existing key."""
    AppPaths.ensure()
    path = AppPaths.STRM_KEY.absolute()
    if not path.exists() and not path.is_symlink():
        fd, temporary = tempfile.mkstemp(prefix=".strm-key-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(32))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass  # Another bootstrap published its complete key first.
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            os.unlink(temporary)
    reset_signing_key_cache()
    return signing_key()


def reset_signing_key_cache() -> None:
    """Drop the in-process key cache so a new data directory is picked up."""
    global _signing_key, _signing_key_path
    _signing_key = None
    _signing_key_path = None


def sign(cloud_path: str, pickcode: str, drive_id: str) -> str:
    # drive_id is part of the message: without it the same file could be
    # requested against a different account's drive.
    return redirect_signature(cloud_path, pickcode, drive_id, signing_key())


def verify_signature(
    cloud_path: str, pickcode: str, drive_id: str, signature: str
) -> bool:
    if not signature or not signature.isascii():
        # ``compare_digest`` 对非 ASCII 的 str 抛 TypeError；/redirect 是公开端点，
        # 一个乱写的 sig 应当是 403，不是 500。
        return False
    return hmac.compare_digest(sign(cloud_path, pickcode, drive_id), signature)


def build_strm_url(
    base_url: str, cloud_path: str, pickcode: str, drive_id: str, *, key: Optional[bytes] = None,
) -> str:
    """Render the single line that goes into a .strm file."""
    base = base_url.strip().rstrip("/")
    if not base:
        raise ValueError("未配置公开重定向地址")
    if is_loopback_base_url(base):
        raise ValueError("公开重定向地址不能使用本机回环地址")
    signature = sign(cloud_path, pickcode, drive_id) if key is None else redirect_signature(cloud_path, pickcode, drive_id, key)
    return (
        f"{base}/redirect?path={quote(cloud_path)}"
        f"&pickcode={quote(pickcode)}&driveId={quote(drive_id)}"
        f"&sig={signature}"
    )


def parse_redirect_url(content: str) -> Optional[Tuple[str, str, str]]:
    """Recover ``(cloud_path, pickcode, drive_id)`` from a URL we once wrote.

    Everything needed to re-sign a .strm lives in the URL itself, so a rebuild
    needs no database lookup and covers files whose pipeline task is long gone.
    Foreign .strm files — other tools write their own URL shapes into the same
    media tree — do not match and are reported as ``None`` so a rebuild leaves
    them alone.
    """
    parts = safe_urlsplit(content.strip())
    if parts.path.rstrip("/") != "/redirect":
        return None
    query = parse_qs(parts.query)
    cloud_path = (query.get("path") or [""])[0]
    pickcode = (query.get("pickcode") or [""])[0]
    if not cloud_path or not pickcode:
        return None
    return cloud_path, pickcode, (query.get("driveId") or [""])[0]


def parse_signed_redirect_url(content: str) -> Optional[Tuple[str, str, str]]:
    """Like :func:`parse_redirect_url`, but only for URLs this service signed.

    Verify the signature before accepting a pickcode read from the media tree.
    Filesystem write access alone must not authorize a new cloud redirect.
    """
    parsed = parse_redirect_url(content)
    if parsed is None:
        return None
    cloud_path, pickcode, drive_id = parsed
    signature = (parse_qs(safe_urlsplit(content.strip()).query).get("sig") or [""])[0]
    if not verify_signature(cloud_path, pickcode, drive_id, signature):
        return None
    return parsed


def atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    """Durably publish a STRM without exposing a partial file to readers."""
    _atomic_publish(path, content.encode("utf-8"), mode)


def atomic_write_bytes(path: Path, content: bytes, mode: int = 0o644) -> None:
    """Same guarantee for sidecar images, which are not text."""
    _atomic_publish(path, content, mode)


def _atomic_publish(path: Path, payload: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        os.chmod(path, mode)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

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
import hashlib
import base64
import logging
import tempfile
import secrets
from typing import Optional, Tuple
from pathlib import Path
from urllib.parse import parse_qs, quote

from app.config import AppPaths
from app.domain import safe_urlsplit

logger = logging.getLogger("strm")

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

_signing_key: Optional[bytes] = None


def is_loopback_base_url(base_url: str) -> bool:
    """Report whether ``base_url`` is only reachable from the NAS itself.

    A player is rarely the machine that runs this service, so a loopback
    redirect address produces .strm files that nothing else can open.
    """
    host = (safe_urlsplit(base_url.strip()).hostname or "").strip().lower()
    return host in LOOPBACK_HOSTS


def signing_key() -> bytes:
    """Return the STRM signing key, creating it on first use."""
    global _signing_key
    if _signing_key is not None:
        return _signing_key
    AppPaths.ensure()
    path: Path = AppPaths.STRM_KEY
    if path.exists():
        key = path.read_bytes()
        if len(key) < 32:
            raise RuntimeError("STRM 签名密钥无效")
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
    _signing_key = key
    return key


def reset_signing_key_cache() -> None:
    """Drop the in-process key cache so a new data directory is picked up."""
    global _signing_key
    _signing_key = None


def sign(cloud_path: str, pickcode: str, drive_id: str) -> str:
    # drive_id is part of the message: without it the same file could be
    # requested against a different account's drive.
    message = "\n".join([cloud_path, pickcode, drive_id]).encode("utf-8")
    digest = hmac.new(signing_key(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def verify_signature(
    cloud_path: str, pickcode: str, drive_id: str, signature: str
) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign(cloud_path, pickcode, drive_id), signature)


def build_strm_url(
    base_url: str, cloud_path: str, pickcode: str, drive_id: str
) -> str:
    """Render the single line that goes into a .strm file."""
    base = base_url.strip().rstrip("/")
    if not base:
        raise ValueError("未配置公开重定向地址")
    if is_loopback_base_url(base):
        raise ValueError("公开重定向地址不能使用本机回环地址")
    return (
        f"{base}/redirect?path={quote(cloud_path)}"
        f"&pickcode={quote(pickcode)}&driveId={quote(drive_id)}"
        f"&sig={sign(cloud_path, pickcode, drive_id)}"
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

    The Emby interception path reads the URL out of Emby's own database rather
    than off the wire, so forgery is not the worry — but anything with write
    access to the media tree could otherwise point a .strm at an arbitrary
    pickcode on our drive and have us mint a link for it.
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
    """Durably publish a STRM without exposing a partial file to Emby."""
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

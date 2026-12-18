"""One operator-pinned, expiring archive attachment. No discovery, writes or retries."""
from __future__ import annotations

import asyncio
import base64
import binascii
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
import re
import stat
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.config import AppPaths
from app.contracts.torrent_manifest import (
    MAX_TORRENT_BASE64, MAX_TORRENT_BYTES, magnet_info_hash, verify_torrent_manifest,
)
from app.services.external_enclosure import EnclosureSourceBusy, enclosure_url, read_enclosure

_FILENAME = "torrent-archive-grant.json"
_LIMIT = 4096
_TTL = timedelta(hours=1)
_FIELDS = {"subscriptionId", "infoHash", "fileSha256", "url", "expiresAt"}
_DENIED = "未能核验已登记的归档清单，未登记下载。"


@dataclass(frozen=True)
class _Grant:
    subscription: str
    info: str
    sha: str
    url: httpx.URL
    expires: datetime


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def _identity(s: os.stat_result) -> tuple[int, ...]:
    return (s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns, s.st_size, s.st_mode, s.st_uid, s.st_nlink)


def _grant(subscription_id: str, magnet_url: str) -> _Grant | None:
    """Read one fixed private regular file, never follow a link or block on a FIFO."""
    path = AppPaths.ROOT / _FILENAME
    try:
        info = magnet_info_hash(magnet_url).hex()
        if str(UUID(subscription_id)) != subscription_id:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            s = os.fstat(fd)
            if (not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) not in {0o400, 0o600}
                    or s.st_uid not in {0, os.geteuid()} or s.st_nlink != 1 or not 0 < s.st_size <= _LIMIT):
                return None
            raw = os.read(fd, _LIMIT + 1)
            if (len(raw) != s.st_size or _identity(s) != _identity(os.fstat(fd))
                    or _identity(s) != _identity(path.lstat())):
                return None
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if (not isinstance(data, dict) or data.keys() != _FIELDS
                or not all(isinstance(v, str) for v in data.values())
                or data["subscriptionId"] != subscription_id or data["infoHash"] != info
                or not re.fullmatch(r"[0-9a-f]{64}", data["fileSha256"])
                or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", data["expiresAt"])):
            return None
        now = datetime.now(UTC)
        expires = datetime.fromisoformat(data["expiresAt"])
        modified = datetime.fromtimestamp(s.st_mtime, UTC)
        if not (now < expires <= min(now, modified) + _TTL and modified <= now + timedelta(seconds=5)):
            return None
        target = data["url"]
        p = urlsplit(target)
        url = enclosure_url(target, p.path, target)
        if (url is None or str(url) != target or "?" in target or not p.path.endswith(".torrent")):
            return None
        return _Grant(subscription_id, info, data["fileSha256"], url, expires)
    except (OSError, ValueError, OverflowError, RecursionError):
        return None


# Never evict an unexpired attempt: even a failed/cancelled lookup is not retried.
# Normally there is exactly one entry. A burst of config changes fails closed.
_attempts: dict[_Grant, Future[str | None]] = {}
_lock = Lock()


def _claim(grant: _Grant) -> tuple[Future[str | None], bool]:
    with _lock:
        now = datetime.now(UTC)
        for old in list(_attempts):
            if old.expires <= now:
                del _attempts[old]
        if grant.expires <= now:
            raise ValueError(_DENIED)
        if grant in _attempts:
            return _attempts[grant], False
        if len(_attempts) >= 4:
            raise ValueError(_DENIED)
        result: Future[str | None] = Future()
        _attempts[grant] = result
        return result, True


def registered_torrent_is_current(subscription_id: str, magnet_url: str, encoded: str) -> bool:
    """Local confirmation guard; neither this check nor a miss contacts the archive."""
    grant = _grant(subscription_id, magnet_url)
    return bool(grant and _matches_proof(grant, magnet_url, encoded)
                and _grant(subscription_id, magnet_url) == grant)


def _matches_proof(grant: _Grant, magnet_url: str, encoded: str) -> bool:
    if not isinstance(encoded, str) or not 0 < len(encoded) <= MAX_TORRENT_BASE64:
        return False
    try:
        raw = base64.b64decode(encoded, validate=True)
        if not 0 < len(raw) <= MAX_TORRENT_BYTES or sha256(raw).hexdigest() != grant.sha:
            return False
        verify_torrent_manifest(magnet_url, encoded)
    except (ValueError, binascii.Error):
        return False
    return True


def registered_torrent_cached(subscription_id: str, magnet_url: str) -> str | None:
    """Use an already verified exact grant without any transport or waiting."""
    grant = _grant(subscription_id, magnet_url)
    if grant is None:
        return None
    with _lock:
        result = _attempts.get(grant)
        encoded = result.result() if result is not None and result.done() else None
    if encoded and _matches_proof(grant, magnet_url, encoded):
        return encoded if _grant(subscription_id, magnet_url) == grant else None
    return None


async def lookup_registered_torrent(subscription_id: str, magnet_url: str) -> dict[str, str] | None:
    """Check at most one exact archive record and return proof, never start a transfer."""
    grant = _grant(subscription_id, magnet_url)
    if grant is None:
        return None
    result, owner = _claim(grant)
    if owner:
        accepted = None
        try:
            raw = await read_enclosure(grant.url)
            if raw and len(raw) <= MAX_TORRENT_BYTES and sha256(raw).hexdigest() == grant.sha:
                encoded = base64.b64encode(raw).decode("ascii")
                verify_torrent_manifest("magnet:?xt=urn:btih:" + grant.info, encoded)
                accepted = encoded
        except (ValueError, EnclosureSourceBusy):
            pass
        finally:
            result.set_result(accepted)
    encoded_result = await asyncio.shield(asyncio.wrap_future(result))
    if _grant(subscription_id, magnet_url) != grant:
        return None
    if not encoded_result or not _matches_proof(grant, magnet_url, encoded_result):
        raise ValueError(_DENIED)
    if _grant(subscription_id, magnet_url) != grant:
        return None
    return {"torrentMetadata": encoded_result, "sourceHost": grant.url.host}

from typing import Any, Optional
from functools import lru_cache
import re

from fastapi import HTTPException

from app.domain import safe_urlsplit
from app.security import redact_sensitive
from app.contracts.media import (
    TMDB_RELATIVE_POSTER as _TMDB_RELATIVE_POSTER,
    TMDB_POSTER_BASE_URL as TMDB_POSTER_BASE_URL,
    tmdb_poster_path as tmdb_poster_path,
)


def public_poster_url(value: Any) -> Optional[str]:
    """Return a browser-safe poster URL for known AutoMedia image sources."""
    if not isinstance(value, str):
        return None
    poster = value.strip()
    if not poster:
        return None

    parsed = safe_urlsplit(poster)
    if not parsed.scheme and not parsed.netloc:
        if re.fullmatch(r"/api/v1/assets/[A-Za-z0-9-]{1,80}/poster", poster):
            return poster
        if (
            _TMDB_RELATIVE_POSTER.fullmatch(parsed.path)
            and ".." not in parsed.path.split("/")
            and not parsed.query
            and not parsed.fragment
        ):
            return f"{TMDB_POSTER_BASE_URL}{parsed.path}"
        return None

    if (
        parsed.scheme == "https"
        and parsed.hostname == "image.tmdb.org"
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.startswith("/t/p/")
        and not parsed.query
        and not parsed.fragment
    ):
        return poster
    return None


def redacted_http_error(status_code: int, exc: BaseException) -> HTTPException:
    """Build an HTTPException whose detail has passed through redact_sensitive.

    路由里把捕获到的异常原样 ``str(exc)`` 塞进 detail 会把密钥、token、分享码
    这类敏感内容直接回给前端，统一走这里再回传。
    """
    if str(exc) == "delivery_binding_changed":
        return HTTPException(status_code, "目录绑定已变，请核对原转存和媒体目录")
    return HTTPException(status_code, redact_sensitive(str(exc)))


def _camel_key_uncached(key: str) -> str:
    parts = key.split('_')
    camel = parts[0] + ''.join(part.capitalize() for part in parts[1:])
    return 'posterURL' if camel == 'posterUrl' else camel


@lru_cache(maxsize=1024)
def _camel_key_cached(key: str) -> str:
    return _camel_key_uncached(key)


def to_camel(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"organizer_proof_json", "delivery_context_json", "drivemby_gate_json", "reconcile_token"}:
                continue
            if key == "pickcode" and "subscription_id" in value and "state" in value:
                continue
            # Cache only bounded schema-like keys, never response values.
            camel = (_camel_key_cached(key) if isinstance(key, str) and len(key) <= 128
                     else _camel_key_uncached(key))
            result[camel] = to_camel(item)
        return result
    if isinstance(value, list):
        return [to_camel(item) for item in value]
    return value

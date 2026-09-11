import re
from typing import Any, Optional

from fastapi import HTTPException

from app.domain import safe_urlsplit
from app.security import redact_sensitive


TMDB_POSTER_BASE_URL = "https://image.tmdb.org/t/p/w342"
_TMDB_RELATIVE_POSTER = re.compile(
    r"^/[A-Za-z0-9_-]+\.(?:jpe?g|png|webp)$", re.IGNORECASE
)


def tmdb_poster_path(value: Any) -> Optional[str]:
    """Return ``value`` only if it is a TMDB relative poster path.

    The subscription record stores a TMDB path, not a display URL.  The
    frontend hands back whatever it was showing, which for an Emby-sourced
    poster is our own ``/api/v1/library/poster/...`` proxy path — storing that
    creates a reference that resolves back to the very item we could not get a
    poster for.  Anything that is not a bare TMDB path is dropped.
    """
    if not isinstance(value, str):
        return None
    poster = value.strip()
    if not poster:
        return None
    if not _TMDB_RELATIVE_POSTER.fullmatch(poster):
        return None
    return poster


def public_poster_url(value: Any) -> Optional[str]:
    """Return a browser-safe poster URL for known MediaAuto image sources."""
    if not isinstance(value, str):
        return None
    poster = value.strip()
    if not poster:
        return None

    parsed = safe_urlsplit(poster)
    if not parsed.scheme and not parsed.netloc:
        if (
            parsed.path.startswith("/api/v1/library/poster/")
            and not parsed.query
            and not parsed.fragment
        ):
            return parsed.path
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
    return HTTPException(status_code, redact_sensitive(str(exc)))


def to_camel(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            camel = key.split("_")[0] + "".join(part.capitalize() for part in key.split("_")[1:])
            if camel == "posterUrl":
                camel = "posterURL"
            result[camel] = to_camel(item)
        return result
    if isinstance(value, list):
        return [to_camel(item) for item in value]
    return value

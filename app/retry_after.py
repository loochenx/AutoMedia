"""Bounds for provider-supplied delays, independent of local risk policy."""

from math import isfinite

MAX_RETRY_AFTER = 3600


def bounded_seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    if not isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, float(MAX_RETRY_AFTER))


def delta_seconds(value: object) -> int | None:
    """HTTP delta-seconds or Telegram's integer, without unbounded int parsing."""
    if type(value) is int:
        return min(value, MAX_RETRY_AFTER) if value >= 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw.isascii() or not raw.isdigit():
        return None
    digits = raw.lstrip("0")
    return MAX_RETRY_AFTER if len(digits) > len(str(MAX_RETRY_AFTER)) else min(int(digits or "0"), MAX_RETRY_AFTER)

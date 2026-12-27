"""Provider not-before deadlines. Bound the clock representation, not the provider's delay."""

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import ceil, isfinite

# Beyond every deadline representable in storage. Unrepresentable waits saturate
# to the end of the UTC calendar, never to an earlier ordinary retry.
MAX_SECONDS = (datetime.max - datetime.min).days * 86400 + 86400
WAIT_SLICE = 3600


def delta_seconds(value: object) -> int | None:
    """HTTP delta-seconds, without unbounded integer conversion."""
    if type(value) is int:
        return min(value, MAX_SECONDS) if value >= 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw.isascii() or not raw.isdigit():
        return None
    digits = raw.lstrip("0")
    return MAX_SECONDS if len(digits) > len(str(MAX_SECONDS)) else min(int(digits or "0"), MAX_SECONDS)


def retry_seconds(value: object, now: datetime) -> int | None:
    seconds = delta_seconds(value)
    if seconds is not None:
        return seconds
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        until = parsedate_to_datetime(value.strip())
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return max(0, ceil((until - now).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def bounded_seconds(value: object) -> float | None:
    seconds = delta_seconds(value)
    if seconds is not None:
        return float(seconds)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return min(number, float(MAX_SECONDS)) if isfinite(number) and number >= 0 else None


def not_before(now: datetime, seconds: float) -> datetime:
    try:
        return now + timedelta(seconds=seconds)
    except OverflowError:
        return datetime.max.replace(tzinfo=timezone.utc)


async def sleep_backoff(seconds: float) -> None:
    """Use cancellable timer slices; never retry a request between slices."""
    while seconds > WAIT_SLICE:
        await asyncio.sleep(WAIT_SLICE)
        seconds -= WAIT_SLICE
    await asyncio.sleep(seconds)

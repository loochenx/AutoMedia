"""Bounded, descending Telegram searches, independent of incremental sync.

The JobCenter owns the Telegram client lock. No network call holds a write
transaction. If interrupted, a page replays through the existing idempotent
message and origin upserts before its search cursor advances.
"""
import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.retry_after import not_before
from app.pipeline_store import iso, parse_iso, utcnow
from app.services.telegram_source import (
    FloodWaitError,
    RECENT_INDEX_BATCH_SIZE,
    RECENT_INDEX_PAGE_DELAY_SECONDS,
    TELEGRAM_SYNC_RETRY_DELAYS_SECONDS,
    TelegramSourceService,
)

_EXHAUSTED = -1
_CACHE_AGE = timedelta(days=7)
_MAX_PAGES = 10
_PAGE_TIMEOUT = 30


@dataclass(frozen=True)
class HistoryResult:
    enabled: bool
    complete: bool
    requests: int
    hits: int
    retry_at: str | None
    error_code: str | None
    channels: int
    completed_channels: int
    days: int | None


def _channels(conn: sqlite3.Connection, query_key: str, now: datetime) -> list[dict[str, Any]]:
    # Expire idle checkpoints only. Long-running searches must keep their
    # original time anchor across all pages and across widening ranges.
    rows = conn.execute(
        """SELECT c.id AS channel_id, c.channel_id AS telegram_id, c.title, c.trust_score,
                  c.access_state, c.next_retry_at, c.last_failure_code,
                  COALESCE(h.started_at, ?) AS started_at, COALESCE(h.cursor_id, 0) AS cursor_id,
                  COALESCE(h.covered_days, 0) AS covered_days, COALESCE(h.failures, 0) AS failures,
                  h.retry_at, h.error_code
           FROM telegram_channel c
           LEFT JOIN telegram_history h ON c.id = h.channel_id AND h.query_key = ?
                                        AND h.updated_at >= ?
           WHERE c.enabled = 1 ORDER BY h.updated_at, c.id""",
        (iso(now), query_key, iso(now - _CACHE_AGE)),
    )
    return [dict(row) for row in rows]


def _save(conn: sqlite3.Connection, query_key: str, channel: dict[str, Any]) -> None:
    with conn:
        conn.execute(
            """INSERT INTO telegram_history
                   (query_key, channel_id, cursor_id, covered_days, started_at, updated_at,
                    failures, retry_at, error_code)
               SELECT :query_key, id, :cursor_id, :covered_days, :started_at, :updated_at,
                      :failures, :retry_at, :error_code
               FROM telegram_channel WHERE id = :channel_id AND enabled = 1
               ON CONFLICT(query_key, channel_id) DO UPDATE SET
                   cursor_id = excluded.cursor_id, covered_days = excluded.covered_days,
                   started_at = excluded.started_at, updated_at = excluded.updated_at,
                   failures = excluded.failures, retry_at = excluded.retry_at,
                   error_code = excluded.error_code""",
            dict(channel, query_key=query_key, updated_at=iso()),
        )


def _covered(channel: dict[str, Any], days: int | None) -> bool:
    covered = int(channel["covered_days"])
    return covered == _EXHAUSTED or (days is not None and covered >= days)


async def _page(
    telegram: TelegramSourceService, channel: dict[str, Any], query: str, days: int | None,
) -> tuple[int, int, int]:
    client = await telegram._authorized_client()
    entity = await telegram._channel_entity(client, channel["telegram_id"])
    title = str(getattr(entity, "title", None) or channel["title"])
    username = str(getattr(entity, "username", None) or "").strip() or None
    anchor = datetime.fromisoformat(channel["started_at"])
    cursor = int(channel["cursor_id"])
    covered = int(channel["covered_days"])
    hits = count = 0
    async for message in client.iter_messages(
        entity, search=query, offset_id=cursor, limit=RECENT_INDEX_BATCH_SIZE,
    ):
        message_id = int(message.id)
        if message_id <= 0 or (cursor and message_id >= cursor):
            raise ValueError("Telegram 历史搜索未返回更早的消息")
        if not telegram._is_deleted_message(message):
            when = message.date
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            age = anchor - when
            if days is not None and age > timedelta(days=days):
                # offset_id is exclusive. Leave the boundary message for
                # the next, wider search, even if this page had no hits.
                return cursor, days, hits
            for window in (90, 365):
                if age > timedelta(days=window):
                    covered = max(covered, window)
            hits += await telegram._index_message(channel, client, entity, message, title, username)
        # Search results are sparse. Gaps and MessageEmpty are never evidence
        # that an indexed message was removed.
        cursor = message_id
        count += 1
        if count >= RECENT_INDEX_BATCH_SIZE:
            return cursor, covered, hits
        if count % 10 == 0:
            await asyncio.sleep(0)
    return cursor, _EXHAUSTED, hits


async def search_history(
    telegram: TelegramSourceService,
    query: str,
    *,
    days: int | None = 90,
    budget: int = 1,
    checkpoint: Callable[[], None] | None = None,
) -> HistoryResult:
    """Search at most one page per enabled channel, oldest checkpoint first.

    days=None widens the existing cursor to the end of history. Hits are
    indexed share references on successful pages, not proof of episode coverage.
    """
    query = " ".join(query.split())
    if not query or days not in (90, 365, None):
        raise ValueError("需要非空搜索词和有效的历史搜索范围")
    key = query.casefold()
    now = utcnow()
    channels = _channels(telegram.conn, key, now)
    account = telegram.conn.execute(
        "SELECT flood_wait_until FROM telegram_account_state WHERE id = 1"
    ).fetchone()
    blocked_until = parse_iso(account["flood_wait_until"]) if account else None
    if blocked_until and blocked_until <= now:
        blocked_until = None
    error = "flood_wait" if blocked_until else None
    retries: list[datetime] = []
    requests = hits = completed = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PAGE_TIMEOUT
    for channel in channels:
        if _covered(channel, days):
            completed += 1
            continue
        if blocked_until:
            continue
        retry = parse_iso(channel["retry_at"]) or now
        sync_retry = parse_iso(channel["next_retry_at"]) or now
        retry = max(retry, sync_retry)
        if channel["access_state"] == "error" and retry <= now:
            retry = now + timedelta(seconds=TELEGRAM_SYNC_RETRY_DELAYS_SECONDS[0])
        if retry > now:
            error = error or channel["error_code"] or channel["last_failure_code"] or "channel_inaccessible"
            retries.append(retry)
            continue
        if requests >= min(budget, _MAX_PAGES) or loop.time() >= deadline:
            retries.append(utcnow() + timedelta(seconds=RECENT_INDEX_PAGE_DELAY_SECONDS))
            continue
        if checkpoint:
            checkpoint()
        requests += 1
        try:
            async with asyncio.timeout_at(deadline):
                cursor_id, covered, found = await _page(telegram, channel, query, days)
        except sqlite3.Error:
            raise
        except Exception as exc:
            failures = channel["failures"] + 1
            delays = TELEGRAM_SYNC_RETRY_DELAYS_SECONDS
            delay = delays[min(failures, len(delays)) - 1]
            kind, code = telegram._classify_sync_error(exc)
            if isinstance(exc, FloodWaitError):
                code = "flood_wait"
                delay = max(1, int(getattr(exc, "seconds", 0) or delay))
            retry = not_before(utcnow(), delay)
            if code == "flood_wait":
                telegram._save_state(flood_wait_until=iso(retry), last_error_code=code)
            if kind == "auth" or code == "flood_wait":
                blocked_until = retry
                error = code
            error = error or code
            retries.append(retry)
            channel.update(failures=failures, retry_at=iso(retry), error_code=code)
        else:
            hits += found
            channel.update(cursor_id=cursor_id, covered_days=covered, failures=0,
                           retry_at=None, error_code=None)
            if _covered(channel, days):
                completed += 1
            else:
                retries.append(utcnow() + timedelta(seconds=RECENT_INDEX_PAGE_DELAY_SECONDS))
        _save(telegram.conn, key, channel)
        if checkpoint:
            checkpoint()

    complete = bool(channels) and completed == len(channels)
    next_retry = blocked_until or min(retries, default=None)
    return HistoryResult(
        enabled=bool(channels), complete=complete, requests=requests, hits=hits,
        retry_at=iso(next_retry) if next_retry and channels and not complete else None,
        error_code=None if complete or not channels else error, channels=len(channels),
        completed_channels=completed, days=days,
    )

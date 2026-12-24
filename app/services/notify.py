import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.config import CredentialStore
from app.retry_after import MAX_RETRY_AFTER, delta_seconds
from app.services.http_clients import service_client


logger = logging.getLogger("notify")

# Telegram caps a photo caption at 1024 characters and rejects the whole
# request when it is longer.  A season that lands eighty scattered episodes is
# the only realistic way to get near that, and losing the notice entirely is a
# worse outcome than losing the tail of one line.
CAPTION_LIMIT = 900
# Past this many runs on one season line the codes stop being readable and
# start being a wall; the count says the rest.
MAX_RUNS_PER_SEASON = 8


def _runs(numbers: Sequence[int]) -> List[Tuple[int, int]]:
    """Collapse sorted episode numbers into (first, last) consecutive runs."""

    spans: List[Tuple[int, int]] = []
    for number in numbers:
        if spans and number == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], number)
        elif not spans or number != spans[-1][1]:
            spans.append((number, number))
    return spans


def season_line(season: int, episodes: Sequence[int]) -> str:
    """One season's episodes as ``S01E05–E08、S01E10``.

    A batch is usually one unbroken run, but 补集 exists precisely to fill
    holes, so a batch of [186, 188] is normal and writing it as a range would
    claim an episode that did not land.
    """

    spans = _runs(sorted(set(episodes)))
    shown = spans[:MAX_RUNS_PER_SEASON]
    parts = [
        f"S{season:02d}E{first:02d}" if first == last
        else f"S{season:02d}E{first:02d}–E{last:02d}"
        for first, last in shown
    ]
    hidden = sum(last - first + 1 for first, last in spans[MAX_RUNS_PER_SEASON:])
    if hidden:
        parts.append(f"等 {hidden} 集")
    return "、".join(parts)


def format_ingest_batch(rows: Sequence[Dict[str, Any]]) -> str:
    """The message for one work's worth of freshly confirmed media.

    ``rows`` are pipeline_task records that all belong to the same
    subscription and share the same completion policy.  Seasons get a line
    each: a batch can straddle two of them, and one 'S01E05 – S02E23' range
    across the boundary would be meaningless.
    """

    if not rows:
        return ""
    from app.application.pipeline_delivery_context import frozen_output_task
    rows=[frozen_output_task(row) for row in rows]
    asset_delivery = all(row.get("completion_policy") == "asset_delivery_v1" for row in rows)
    if asset_delivery and any(row.get("asset_delivery_status") != "delivered" for row in rows):
        return "资产交付待核对"
    title = str(rows[0].get("title") or "").strip() or "未命名"
    if all(row.get("media_kind") == "movie" for row in rows):
        if asset_delivery:
            return f"🎬 {title} · 资产已交付\nSTRM 已验证 · 识别状态见任务"[:CAPTION_LIMIT]
        return f"🎬 {title} · 已入库\n历史入库记录"[:CAPTION_LIMIT]

    seasons: Dict[int, List[int]] = {}
    for row in rows:
        if row.get("media_kind") == "movie":
            continue
        seasons.setdefault(int(row.get("season") or 0), []).append(
            int(row.get("episode") or 0)
        )
    total = sum(len(set(episodes)) for episodes in seasons.values())
    lines = [f"🎬 {title} · {'资产已交付' if asset_delivery else '入库'} {total} 集"]
    lines.extend(
        season_line(season, seasons[season]) for season in sorted(seasons)
    )
    lines.append("STRM 已验证 · 识别状态见任务" if asset_delivery else "历史入库记录")
    return "\n".join(lines)[:CAPTION_LIMIT]


class NoticeRetry(Exception):
    def __init__(self, seconds: int):
        super().__init__("Telegram 暂时无法接收通知")
        self.seconds = seconds


class NoticeUnconfirmed(Exception):
    """The POST may have reached Telegram."""


def valid_bot_token(token: str) -> bool:
    # A Bot API token must fit in one URL path segment, without escapes.
    return bool(re.fullmatch(r"[A-Za-z0-9_:-]+", token))


def retry_after_seconds(value: Any) -> int:
    seconds = delta_seconds(value)
    if seconds is not None:
        return max(1, seconds)
    if isinstance(value, str) and len(value) <= 128:
        raw = value.strip()
        try:
            until = parsedate_to_datetime(raw)
            return min(MAX_RETRY_AFTER, max(1, ceil((until - datetime.now(timezone.utc)).total_seconds())))
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


def telegram_retry_after_seconds(response: httpx.Response, payload: Any) -> Optional[int]:
    """For a Bot API rate limit, respect the longest advertised delay."""
    if not isinstance(payload, dict):
        payload = {}
    if response.status_code != 429 and payload.get("error_code") != 429:
        return None
    parameters = payload.get("parameters")
    header = retry_after_seconds(response.headers.get("Retry-After"))
    body = retry_after_seconds(parameters.get("retry_after")) if isinstance(parameters, dict) else 0
    return max(header, body) or 60


def _delivery_confirmed(response: httpx.Response, *, photo: bool = False) -> bool:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    retry_after = telegram_retry_after_seconds(response, payload)
    if retry_after is not None:
        raise NoticeRetry(retry_after)
    if photo and response.status_code == 400:
        description = str(payload.get("description", "")).lower()
        if any(term in description for term in ("photo", "image", "file", "media", "http url", "caption")):
            return False
    if 400 <= response.status_code < 500:
        raise NoticeRetry(900)
    if not response.is_success or payload.get("ok") is not True:
        raise NoticeUnconfirmed("Telegram 未确认送达")
    return True


class NotifyRouter:
    """Telegram Bot-only notification service for completed media ingestion."""

    def __init__(self, proxy: Optional[str] = None):
        self.proxy = proxy

    def _httpx_client(self) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=2, max_connections=4)
        proxy = self.proxy.strip() if self.proxy and self.proxy.strip() else None
        return httpx.AsyncClient(limits=limits, timeout=10.0, proxy=proxy)

    async def send(
        self,
        text: str,
        channel_id: Optional[str] = None,
        photo: Optional[str] = None,
    ) -> None:
        """Post one notice, with the poster when there is one.

        No ``parse_mode``: the message carries no markup, and the Markdown one
        this used to send would 400 the whole request on any title holding an
        underscore or asterisk.

        The poster is decoration.  Telegram fetches that URL from its own
        servers and answers 400 when it cannot, so a dead or unreachable image
        must not take the notice down with it -- hence the plain-text retry.
        """

        try:
            credentials = CredentialStore.load()
        except (OSError, ValueError, RuntimeError):
            raise NoticeRetry(60) from None
        token = credentials.get("telegram.bot.token")
        chat_id = (
            credentials.get(f"telegram.bot.chat.{channel_id}") if channel_id else None
        ) or credentials.get("telegram.bot.chat.default")
        if not token or not chat_id:
            logger.info("Telegram Bot 入库通知未配置，已跳过")
            return
        if not valid_bot_token(token):
            raise NoticeRetry(900)
        try:
            async with service_client("notify", self.proxy, self._httpx_client) as client:
                if photo:
                    response = await client.post(
                        f"https://api.telegram.org/bot{token}/sendPhoto",
                        json={"chat_id": chat_id, "photo": photo, "caption": text},
                    )
                    if _delivery_confirmed(response, photo=True):
                        return
                    # Telegram explicitly rejected the photo. A text POST
                    # cannot duplicate it and also covers an invalid caption.
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text},
                )
                _delivery_confirmed(response)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise NoticeRetry(60) from None
        except httpx.RequestError:
            raise NoticeUnconfirmed("Telegram 未确认送达") from None

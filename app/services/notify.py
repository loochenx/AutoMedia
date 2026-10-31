import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.config import CredentialStore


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

        token = CredentialStore.get("telegram.bot.token")
        chat_id = (
            CredentialStore.get(f"telegram.bot.chat.{channel_id}")
            if channel_id else None
        ) or CredentialStore.get("telegram.bot.chat.default")
        if not token or not chat_id:
            logger.info("Telegram Bot 入库通知未配置，已跳过")
            return
        try:
            async with self._httpx_client() as client:
                sent = False
                if photo:
                    response = await client.post(
                        f"https://api.telegram.org/bot{token}/sendPhoto",
                        json={"chat_id": chat_id, "photo": photo, "caption": text},
                    )
                    sent = response.status_code == 200
                    if not sent:
                        logger.info("Telegram Bot 海报发送失败，改发纯文本")
                if not sent:
                    response = await client.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        json={"chat_id": chat_id, "text": text},
                    )
                    response.raise_for_status()
            logger.info("Telegram Bot 入库通知发送成功")
        except Exception:
            logger.exception("Telegram Bot 入库通知发送失败")

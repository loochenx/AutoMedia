"""Narrow MoviePilot input contract; parsing never writes or schedules work.

Only TMDB movies and explicit TV seasons are supported. This boundary does not
accept an owner, runtime state, save path or queue options from the player.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from app.contracts.subscriptions import SubscriptionCommand


FIELDS = frozenset({"media_source", "media_id", "tmdbid", "name", "type", "year", "season"})
KINDS = {"电影": "movie", "电视剧": "tv"}


class MoviePilotSubscriptionError(ValueError):
    """An unsupported or ambiguous request, with no raw input in its message."""


@dataclass(frozen=True, slots=True)
class MoviePilotSubscription:
    command: SubscriptionCommand
    year: str | None


def _integer(value: object, field: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise MoviePilotSubscriptionError(f"{field}须为整数")
    text = str(value)
    if len(text) > 19 or re.fullmatch(r"0|[1-9][0-9]*", text) is None:
        raise MoviePilotSubscriptionError(f"{field}须为整数")
    number = int(text)
    if number < (0 if allow_zero else 1) or number > 2**63 - 1:
        raise MoviePilotSubscriptionError(f"{field}超出支持范围")
    return number


def parse_moviepilot_subscription(payload: Mapping[str, object]) -> MoviePilotSubscription:
    """Translate the supported write fields without guessing media or scope.

    A year is display metadata, not an invented release date. In particular,
    missing TV season never becomes S00 or a subscription to the whole show.
    """
    if not isinstance(payload, Mapping) or set(payload) - FIELDS:
        raise MoviePilotSubscriptionError("包含不支持的订阅字段")
    if payload.get("media_source") != "themoviedb":
        raise MoviePilotSubscriptionError("仅支持 TMDB 来源")
    tmdb_id = _integer(payload.get("media_id"), "媒体编号")
    if "tmdbid" in payload and _integer(payload["tmdbid"], "TMDB 编号") != tmdb_id:
        raise MoviePilotSubscriptionError("媒体编号不一致")

    media_type = payload.get("type")
    if not isinstance(media_type, str) or media_type not in KINDS:
        raise MoviePilotSubscriptionError("不支持的媒体类型")
    kind = KINDS[media_type]
    season = None
    if kind == "tv":
        season = _integer(payload.get("season"), "季号", allow_zero=True)
    elif payload.get("season") is not None:
        raise MoviePilotSubscriptionError("电影不接受季号")

    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise MoviePilotSubscriptionError("缺少作品名称")
    year = payload.get("year")
    if year is not None and (not isinstance(year, str) or re.fullmatch(r"[0-9]{4}", year) is None):
        raise MoviePilotSubscriptionError("年份须为四位数字")

    return MoviePilotSubscription(
        SubscriptionCommand(title=name.strip(), tmdb_id=tmdb_id, kind=kind, season=season),
        year,
    )

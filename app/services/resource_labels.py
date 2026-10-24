"""Pure resource labels and stable hashes, with no database or provider client."""

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence
from app.domain import normalize_title

EVIDENCE_LABEL_PREFIX_RE = re.compile(r"^\s*(?:名称|資源名稱|资源名称)\s*[:：]\s*")
EVIDENCE_LABEL_LIMIT = 48


def evidence_label(title: Optional[str]) -> str:
    """季号对照的证据卡上给人看的那一行。

    ``resource_origin.title`` 存的是整条 TG 原文——往下翻是简介、几家网盘的
    分享链接和提取码。证据要写进 ``season_alias.evidence_json`` 再渲染到订阅
    详情页，把原文照搬过去等于给分享码开了第二个落点。这里只留第一行、砍掉
    链接起点之后的一切，够认出是哪份资源就行。
    """

    first_line = str(title or "").splitlines()[0] if title else ""
    first_line = EVIDENCE_LABEL_PREFIX_RE.sub("", first_line)
    for marker in ("http://", "https://", "magnet:", "ed2k:"):
        index = first_line.lower().find(marker)
        if index >= 0:
            first_line = first_line[:index]
    first_line = first_line.strip()
    if len(first_line) > EVIDENCE_LABEL_LIMIT:
        first_line = first_line[:EVIDENCE_LABEL_LIMIT].rstrip() + "…"
    return first_line


def query_hash(query: str, media_kind: str, season: int) -> str:
    payload = f"{normalize_title(query)}|{media_kind}|{int(season or 0)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def source_key(*values: Any) -> str:
    payload = "\x1f".join(str(value or "") for value in values)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _episode_parts(episodes: Sequence[int]) -> List[str]:
    values = sorted({int(value) for value in episodes if int(value) > 0})
    if not values:
        return []
    parts: List[str] = []
    start = previous = values[0]
    for value in values[1:]:
        if value == previous + 1:
            previous = value
            continue
        parts.append(
            f"E{start:02d}-E{previous:02d}" if start != previous else f"E{start:02d}"
        )
        start = previous = value
    parts.append(
        f"E{start:02d}-E{previous:02d}" if start != previous else f"E{start:02d}"
    )
    return parts


def coverage_label(groups: Sequence[Dict[str, Any]]) -> str:
    ordered = sorted(groups, key=lambda item: int(item.get("season") or 0))
    if not ordered:
        return ""
    seasons = [int(item.get("season") or 0) for item in ordered]
    if (
        len(ordered) > 1
        and seasons == list(range(seasons[0], seasons[-1] + 1))
        and all(
            item.get("coverageKind") == "season_pack" and not item.get("episodes")
            for item in ordered
        )
    ):
        return f"S{seasons[0]:02d}-S{seasons[-1]:02d} 全集"
    labels: List[str] = []
    for group in ordered:
        season = int(group.get("season") or 0)
        episodes = _episode_parts(group.get("episodes") or [])
        if episodes:
            labels.append(f"S{season:02d}{'、'.join(episodes)}")
        elif group.get("coverageKind") == "season_pack":
            labels.append(f"S{season:02d} 全集")
        else:
            labels.append(f"S{season:02d}")
    return "、".join(labels)


def display_name(title: str, year: Optional[int], coverage_label: str) -> str:
    base = (title or "").strip() or "未识别资源"
    if year:
        base = f"{base}（{int(year)}）"
    return f"{base}· {coverage_label}" if coverage_label else base

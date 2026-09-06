"""发布组的季号翻译成 TMDB 的坐标。

两套编号并存是常态，而且写法不止一种：

* **季内重编号**：一念永恒的 ``S03E01`` 是 TMDB 的 ``S01E107``（偏移 +106）。
* **季标签 + 连续集号**：沧元图的 ``S02E63`` 就是 TMDB 的第 63 集（偏移 0），
  季标签只是装饰——它 TMDB 上只有 101 集单季，而资源已经写到 ``S03E66``。
* **整部剧当第一季**：``S01E107`` 一路排下去，而 TMDB 分了好几季。这时候一个
  发布组季号要**分段**——第 1–15 集在 TMDB 第 1 季，第 16–30 集在第 2 季。

所以一条对照由若干 ``AliasSegment`` 组成，每段管一截发布组集号。前两种写法只是
「一段」的特例。

候选由 TMDB 剧集组和各季长度给出，**判据是日期**：把资源里最大的那个集号按候选
翻成 TMDB 集号，看它的播出日期和资源的发布日期差几天。对得上的那个候选才是真的。
剧集组本身不能盲信——沧元图有两组是空的，遮天的「年番」组停在 E157 而文件已经到
E179。

判定归判定，应用归应用：算出来的映射即使够硬也只写 ``state='active'``，
``applied_at`` 仍是空的，资源库覆盖一个字节都不动，等人点「应用到资源库」。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# 最优候选的每一条证据都要落在 7 天内：发布组压制、上传总比播出晚一点，但不会
# 晚上一周。次优候选必须差过 30 天才算「分得开」——两个候选都说得通的时候，
# 挑一个出来是猜，不是判。
_MATCH_TOLERANCE_DAYS = 7
_RUNNER_UP_MARGIN_DAYS = 30
_MIN_EVIDENCE = 2


@dataclass(frozen=True)
class AliasSegment:
    """一截发布组集号：``[publisher_from, publisher_from + episode_span - 1]``。

    ``episode_span`` 为空表示不封顶（「季标签只是装饰」那一档，集号一路往上都
    算数）。``episode_offset`` 的方向固定为 **TMDB 集号 = offset + 发布组集号**，
    整部剧当第一季时它是负的——第 16 集要落到 TMDB 第 2 季第 1 集，偏移 −15。
    """

    publisher_from: int
    episode_span: Optional[int]
    tmdb_season: int
    episode_offset: int

    @property
    def publisher_to(self) -> Optional[int]:
        if not self.episode_span:
            return None
        return self.publisher_from + int(self.episode_span) - 1

    def contains(self, publisher_episode: int) -> bool:
        if int(publisher_episode) < self.publisher_from:
            return False
        end = self.publisher_to
        return end is None or int(publisher_episode) <= end

    def to_tmdb(self, publisher_episode: int) -> Optional[Tuple[int, int]]:
        if not self.contains(publisher_episode):
            return None
        return self.tmdb_season, self.episode_offset + int(publisher_episode)

    def from_tmdb(self, season: int, episode: int) -> Optional[int]:
        if int(season) != self.tmdb_season:
            return None
        publisher_episode = int(episode) - self.episode_offset
        if publisher_episode <= 0 or not self.contains(publisher_episode):
            return None
        return publisher_episode


@dataclass(frozen=True)
class AliasCandidate:
    """一个候选方案：发布组的第 N 季拆成这几段，各自落到哪。"""

    segments: Tuple[AliasSegment, ...]
    label: str

    @classmethod
    def plain(
        cls,
        tmdb_season: int,
        episode_offset: int,
        episode_span: Optional[int],
        label: str,
    ) -> "AliasCandidate":
        """整季一段、从发布组第 1 集数起——绝大多数对照都是这个形状。"""

        return cls(
            (AliasSegment(1, episode_span, tmdb_season, episode_offset),), label
        )

    def to_tmdb(self, publisher_episode: int) -> Optional[Tuple[int, int]]:
        for segment in self.segments:
            mapped = segment.to_tmdb(publisher_episode)
            if mapped is not None:
                return mapped
        return None


def _absolute_candidate(
    season_lengths: Sequence[Tuple[int, int]],
) -> Optional[AliasCandidate]:
    """整部剧被当成第一季、集号一路连续排下去的那一档。

    发布组的第 107 集，按 TMDB 各季长度顺着数下去落在哪一季第几集，就是哪。
    TMDB 本来就只有一季的剧不需要这个候选——那跟「偏移 0」是同一件事。
    """

    usable = [(season, count) for season, count in season_lengths if count > 0]
    if len(usable) < 2:
        return None
    segments = []
    running = 0
    for season, count in usable:
        segments.append(AliasSegment(running + 1, count, season, -running))
        running += count
    return AliasCandidate(
        tuple(segments),
        f"集号是全剧连续编号，按 TMDB {len(usable)} 季的长度顺着排下来",
    )


def _landing(candidate: AliasCandidate) -> Tuple[Tuple[int, int], ...]:
    """一个候选的落点：每段翻到哪一季、偏移多少。段长不算在内。"""

    return tuple(
        (segment.tmdb_season, segment.episode_offset) for segment in candidate.segments
    )


def candidate_offsets(
    groups: Sequence[Dict[str, Any]],
    publisher_season: int,
    season_lengths: Sequence[Tuple[int, int]] = (),
) -> List[AliasCandidate]:
    """剧集组、各季长度、外加一个「偏移 0」，一起当候选让日期去挑。

    每一段剧集组的首集带着它在 TMDB 本体里的坐标，减一就是偏移。段序号和发布组
    的季号往往对得上（第 3 段 = 第 3 季），但不保证，所以**所有**段都当候选。
    """

    candidates = [
        AliasCandidate.plain(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号")
    ]
    # 认「落点」不认段长：偏移相同的两个候选只是同一条换算规则的宽窄写法，
    # 窄的那个只会少认几条证据，留着它反而给次优判据添噪音。
    seen = {_landing(candidates[0])}
    absolute = _absolute_candidate(season_lengths)
    if absolute is not None and _landing(absolute) not in seen:
        seen.add(_landing(absolute))
        candidates.append(absolute)
    for group in groups:
        episodes = [item for item in group.get("episodes") or [] if item.get("episode")]
        if not episodes:
            continue
        first = episodes[0]
        season = int(first.get("season") or 1)
        offset = int(first.get("episode") or 1) - 1
        candidate = AliasCandidate.plain(season, offset, len(episodes), "")
        if _landing(candidate) in seen:
            continue
        seen.add(_landing(candidate))
        order = int(group.get("order") or 0)
        name = str(group.get("name") or "").strip()
        label = f"剧集组第 {order} 段" + (f"「{name}」" if name else "")
        if order == publisher_season:
            label += "（段序号与发布组季号一致）"
        candidates.append(AliasCandidate(candidate.segments, label))
    return candidates


def _days_apart(published_at: Optional[str], air_date: Optional[str]) -> Optional[int]:
    if not published_at or not air_date:
        return None
    try:
        published = datetime.fromisoformat(str(published_at).replace("Z", "+00:00")).date()
        aired = date.fromisoformat(str(air_date)[:10])
    except ValueError:
        return None
    return abs((published - aired).days)


def score_candidates(
    candidates: Sequence[AliasCandidate],
    evidence: Sequence[Dict[str, Any]],
    air_dates: Dict[Tuple[int, int], str],
) -> List[Dict[str, Any]]:
    """每个候选逐条证据打分，按「最大差」从小到大排。

    取每份资源里**最大**的那个集号：整包资源的发布日期对应的是它最新的一集，
    拿第一集去比会凭空差出一整季的时间。集号落在候选的所有分段之外就跳过——
    硬翻会指到别人身上。
    """

    scored = []
    for candidate in candidates:
        diffs: List[Dict[str, Any]] = []
        for row in evidence:
            episodes = [int(value) for value in row.get("episodes") or [] if int(value) > 0]
            if not episodes:
                continue
            publisher_episode = max(episodes)
            mapped = candidate.to_tmdb(publisher_episode)
            if mapped is None:
                continue
            tmdb_season, tmdb_episode = mapped
            air_date = air_dates.get((tmdb_season, tmdb_episode))
            days = _days_apart(row.get("published_at"), air_date)
            if days is None:
                continue
            diffs.append({
                "title": row.get("title"),
                "publisherEpisode": publisher_episode,
                "tmdbSeason": tmdb_season,
                "tmdbEpisode": tmdb_episode,
                "publishedAt": str(row.get("published_at"))[:10],
                "airDate": str(air_date)[:10],
                "days": days,
            })
        scored.append({
            "candidate": candidate,
            "matches": diffs,
            "worst": max((item["days"] for item in diffs), default=None),
            "best": min((item["days"] for item in diffs), default=None),
        })
    return sorted(
        scored,
        key=lambda item: (item["worst"] is None, item["worst"] if item["worst"] is not None else 0),
    )


def decide(scored: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """判据：最优的每条证据都在 7 天内，次优最好的一条也差过 30 天。

    分不开就返回 pending——摆出证据等人看，比替人猜一个强。
    """

    usable = [item for item in scored if item["matches"]]
    if not usable:
        return None
    winner = usable[0]
    if len(winner["matches"]) < _MIN_EVIDENCE:
        state = "pending"
        reason = f"只有 {len(winner['matches'])} 份资源能对上日期，不足以判定"
    elif winner["worst"] is not None and winner["worst"] > _MATCH_TOLERANCE_DAYS:
        state = "pending"
        reason = f"最接近的方案仍有一条差 {winner['worst']} 天"
    else:
        runner_up = next(
            (item["best"] for item in usable[1:] if item["best"] is not None), None
        )
        if runner_up is not None and runner_up <= _RUNNER_UP_MARGIN_DAYS:
            state = "pending"
            reason = f"另一个方案也只差 {runner_up} 天，两个都说得通"
        else:
            state = "active"
            reason = "发布日期与播出日期逐条对上，且没有第二个说得通的方案"
    return {
        "candidate": winner["candidate"],
        "state": state,
        "reason": reason,
        "matches": winner["matches"],
        "alternatives": [
            {"label": item["candidate"].label, "best": item["best"]}
            for item in usable[1:3]
        ],
    }


class SeasonAliasStore:
    """``season_alias`` 表的读写。判定与应用分开，这里两件事都只记不做。

    一个发布组季号可能占好几行（一行一段），所以对外的读写一律**按季号成组**：
    人点的是「发布组第 3 季这条对照」，不是其中某一段。
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def applied_map(
        self, tmdb_id: int, media_kind: str = "tv"
    ) -> Dict[int, List[Dict[str, Any]]]:
        """已经应用的映射，按发布组季号索引，每季一串分段。翻译的三处都读它。"""

        rows = self.conn.execute(
            """SELECT publisher_season, publisher_episode_from, tmdb_season,
                      episode_offset, episode_span
                 FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ? AND state = 'active'
                  AND applied_at IS NOT NULL
                ORDER BY publisher_season, publisher_episode_from""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        applied: Dict[int, List[Dict[str, Any]]] = {}
        for row in rows:
            applied.setdefault(int(row["publisher_season"]), []).append(dict(row))
        return applied

    def list_for(self, tmdb_id: int, media_kind: str = "tv") -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ?
                ORDER BY publisher_season, publisher_episode_from""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        return [dict(row) for row in rows]

    def segments_for(
        self, tmdb_id: int, publisher_season: int, media_kind: str = "tv"
    ) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?
                ORDER BY publisher_episode_from""",
            (int(tmdb_id), media_kind, int(publisher_season)),
        ).fetchall()
        return [dict(row) for row in rows]

    def record(
        self,
        tmdb_id: int,
        publisher_season: int,
        decision: Dict[str, Any],
        media_kind: str = "tv",
        source: str = "tmdb_group",
    ) -> List[Dict[str, Any]]:
        """写下判定结果，一段一行。**已经被人处理过的不覆盖**——人说了算。"""

        candidate: AliasCandidate = decision["candidate"]
        now = datetime.now().isoformat()
        evidence = json.dumps({
            "reason": decision["reason"],
            "label": candidate.label,
            "matches": decision["matches"],
            "alternatives": decision["alternatives"],
        }, ensure_ascii=False)
        existing = self.segments_for(tmdb_id, publisher_season, media_kind)
        if any(row["applied_at"] or row["state"] == "rejected" for row in existing):
            return existing
        created = {int(row["publisher_episode_from"]): row for row in existing}
        with self.conn:
            # 分段数可能变（原来一段，重判之后跨了三季），整季重写最省心。
            self.conn.execute(
                """DELETE FROM season_alias
                    WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
                (int(tmdb_id), media_kind, int(publisher_season)),
            )
            for segment in candidate.segments:
                previous = created.get(segment.publisher_from)
                self.conn.execute(
                    """INSERT INTO season_alias
                       (id, tmdb_id, media_kind, publisher_season,
                        publisher_episode_from, tmdb_season, episode_offset,
                        episode_span, state, source, evidence_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(previous["id"]) if previous else str(uuid.uuid4()),
                        int(tmdb_id), media_kind, int(publisher_season),
                        segment.publisher_from, segment.tmdb_season,
                        segment.episode_offset, segment.episode_span,
                        decision["state"], source, evidence,
                        str(previous["created_at"]) if previous else now, now,
                    ),
                )
        return self.segments_for(tmdb_id, publisher_season, media_kind)

    def set_applied(
        self, tmdb_id: int, publisher_season: int, applied: bool, media_kind: str = "tv"
    ) -> List[Dict[str, Any]]:
        """整季一起应用或撤回——半截生效的对照只会把覆盖写成一半。"""

        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """UPDATE season_alias
                      SET applied_at = ?, state = ?, updated_at = ?
                    WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
                (
                    now if applied else None, "active" if applied else "pending", now,
                    int(tmdb_id), media_kind, int(publisher_season),
                ),
            )
        return self.segments_for(tmdb_id, publisher_season, media_kind)

    def reject(
        self, tmdb_id: int, publisher_season: int, media_kind: str = "tv"
    ) -> List[Dict[str, Any]]:
        """人说这是错的。记成 rejected，探测作业不再覆盖它。"""

        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """UPDATE season_alias SET state = 'rejected', applied_at = NULL,
                       updated_at = ?
                    WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
                (now, int(tmdb_id), media_kind, int(publisher_season)),
            )
        return self.segments_for(tmdb_id, publisher_season, media_kind)


def translate(
    aliases: Dict[int, List[Dict[str, Any]]], season: int, episode: int
) -> Optional[Tuple[int, int]]:
    """发布组坐标 → TMDB 坐标。没有映射、或者集号落在所有分段之外，返回 None。"""

    for row in aliases.get(int(season)) or []:
        start = int(row["publisher_episode_from"])
        if int(episode) < start:
            continue
        span = row.get("episode_span")
        if span and int(episode) > start + int(span) - 1:
            continue
        return int(row["tmdb_season"]), int(row["episode_offset"]) + int(episode)
    return None


def _alias_episode_reach(rows: Sequence[Dict[str, Any]]) -> List[int]:
    """一条对照管得到的全部发布组集号——只有每段都封了顶才数得出来。"""

    numbers: List[int] = []
    for row in rows:
        span = row.get("episode_span")
        if not span:
            return []
        start = int(row["publisher_episode_from"])
        numbers.extend(range(start, start + int(span)))
    return numbers


def translate_groups(
    groups: Sequence[Dict[str, Any]], aliases: Dict[int, List[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """把一份资源的季集覆盖整体翻译到 TMDB 坐标。

    没有映射的季原样放行——翻译不了就保持现状，全程零回归。

    整季包是个例外：它不写集号，直接说「第 3 季都在这」。翻译成 TMDB 之后不能
    再叫「整季」——发布组的第 3 季只是 TMDB 第 1 季里的 59 集，说成整季就等于
    替另外 141 集打了包票。分段都封了顶时就把它摊成那几集；有一段不封顶就整条
    丢掉，宁可少认也不能虚报。
    """

    if not aliases:
        return list(groups)
    translated: List[Dict[str, Any]] = []
    for group in groups:
        season = int(group.get("season") or 0)
        alias = aliases.get(season)
        if not alias:
            translated.append(dict(group))
            continue
        episodes = [int(value) for value in group.get("episodes") or [] if int(value) > 0]
        if not episodes:
            episodes = _alias_episode_reach(alias)
            if not episodes:
                continue
        mapped = [
            pair for pair in (translate(aliases, season, episode) for episode in episodes)
            if pair is not None
        ]
        if not mapped:
            continue
        by_season: Dict[int, List[int]] = {}
        for tmdb_season, tmdb_episode in mapped:
            by_season.setdefault(tmdb_season, []).append(tmdb_episode)
        for tmdb_season, numbers in by_season.items():
            translated.append({
                "season": tmdb_season,
                "episodes": sorted(set(numbers)),
                "coverageKind": "episode",
                "aliasedFrom": season,
            })
    return translated


def untranslate(
    aliases: Dict[int, List[Dict[str, Any]]], season: int, episode: int
) -> List[Tuple[int, int]]:
    """TMDB 坐标 → 发布组可能写成的样子。一集可能落在不止一个别名里。"""

    found = []
    for publisher_season, rows in aliases.items():
        for row in rows:
            segment = AliasSegment(
                int(row["publisher_episode_from"]),
                int(row["episode_span"]) if row.get("episode_span") else None,
                int(row["tmdb_season"]),
                int(row["episode_offset"]),
            )
            publisher_episode = segment.from_tmdb(int(season), int(episode))
            if publisher_episode is not None:
                found.append((int(publisher_season), publisher_episode))
    return found

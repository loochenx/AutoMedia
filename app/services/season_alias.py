"""发布组的季号翻译成 TMDB 的坐标。

两套编号并存是常态，而且写法不止一种：

* **季内重编号**：一念永恒的 ``S03E01`` 是 TMDB 的 ``S01E107``（偏移 +106）。
* **季标签 + 连续集号**：沧元图的 ``S02E63`` 就是 TMDB 的第 63 集（偏移 0），
  季标签只是装饰——它 TMDB 上只有 101 集单季，而资源已经写到 ``S03E66``。

候选偏移由 TMDB 剧集组给出，**判据是日期**：把资源里最大的那个集号按候选偏移
翻成 TMDB 集号，看它的播出日期和资源的发布日期差几天。对得上的那个偏移才是
真的。剧集组本身不能盲信——沧元图有两组是空的，遮天的「年番」组停在 E157 而
文件已经到 E179。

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
class AliasCandidate:
    """一个候选：发布组的第 N 季，从 TMDB 的哪一集开始，共多少集。"""

    tmdb_season: int
    episode_offset: int
    episode_span: Optional[int]
    label: str


def candidate_offsets(
    groups: Sequence[Dict[str, Any]], publisher_season: int
) -> List[AliasCandidate]:
    """剧集组给出候选，外加一个「偏移 0」——季标签是装饰的那一档。

    每一段的首集带着它在 TMDB 本体里的坐标，减一就是偏移。段序号和发布组的季
    号往往对得上（第 3 段 = 第 3 季），但不保证，所以**所有**段都当候选，让
    日期去挑。
    """

    candidates = [AliasCandidate(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号")]
    seen = {(1, 0)}
    for group in groups:
        episodes = [item for item in group.get("episodes") or [] if item.get("episode")]
        if not episodes:
            continue
        first = episodes[0]
        season = int(first.get("season") or 1)
        offset = int(first.get("episode") or 1) - 1
        key = (season, offset)
        if key in seen:
            continue
        seen.add(key)
        order = int(group.get("order") or 0)
        name = str(group.get("name") or "").strip()
        label = f"剧集组第 {order} 段" + (f"「{name}」" if name else "")
        if order == publisher_season:
            label += "（段序号与发布组季号一致）"
        candidates.append(AliasCandidate(season, offset, len(episodes), label))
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
    拿第一集去比会凭空差出一整季的时间。
    """

    scored = []
    for candidate in candidates:
        diffs: List[Dict[str, Any]] = []
        for row in evidence:
            episodes = [int(value) for value in row.get("episodes") or [] if int(value) > 0]
            if not episodes:
                continue
            publisher_episode = max(episodes)
            if candidate.episode_span and publisher_episode > candidate.episode_span:
                # 越界了：这一段没有这么多集，硬翻会指到别人身上。
                continue
            tmdb_episode = candidate.episode_offset + publisher_episode
            air_date = air_dates.get((candidate.tmdb_season, tmdb_episode))
            days = _days_apart(row.get("published_at"), air_date)
            if days is None:
                continue
            diffs.append({
                "title": row.get("title"),
                "publisherEpisode": publisher_episode,
                "tmdbSeason": candidate.tmdb_season,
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
            {
                "label": item["candidate"].label,
                "episodeOffset": item["candidate"].episode_offset,
                "best": item["best"],
            }
            for item in usable[1:3]
        ],
    }


class SeasonAliasStore:
    """``season_alias`` 表的读写。判定与应用分开，这里两件事都只记不做。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def applied_map(self, tmdb_id: int, media_kind: str = "tv") -> Dict[int, Dict[str, Any]]:
        """已经应用的映射，按发布组季号索引。翻译的三处都读它。"""

        rows = self.conn.execute(
            """SELECT publisher_season, tmdb_season, episode_offset, episode_span
                 FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ? AND state = 'active'
                  AND applied_at IS NOT NULL""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        return {int(row["publisher_season"]): dict(row) for row in rows}

    def list_for(self, tmdb_id: int, media_kind: str = "tv") -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ?
                ORDER BY publisher_season""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        return [dict(row) for row in rows]

    def record(
        self,
        tmdb_id: int,
        publisher_season: int,
        decision: Dict[str, Any],
        media_kind: str = "tv",
        source: str = "tmdb_group",
    ) -> Dict[str, Any]:
        """写下判定结果。**已经被人处理过的不覆盖**——人说了算。"""

        candidate: AliasCandidate = decision["candidate"]
        now = datetime.now().isoformat()
        evidence = json.dumps({
            "reason": decision["reason"],
            "label": candidate.label,
            "matches": decision["matches"],
            "alternatives": decision["alternatives"],
        }, ensure_ascii=False)
        existing = self.conn.execute(
            """SELECT id, state, applied_at FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
            (int(tmdb_id), media_kind, int(publisher_season)),
        ).fetchone()
        with self.conn:
            if existing and (existing["applied_at"] or existing["state"] == "rejected"):
                return dict(existing)
            alias_id = str(existing["id"]) if existing else str(uuid.uuid4())
            self.conn.execute(
                """INSERT INTO season_alias
                   (id, tmdb_id, media_kind, publisher_season, tmdb_season,
                    episode_offset, episode_span, state, source, evidence_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tmdb_id, media_kind, publisher_season) DO UPDATE SET
                     tmdb_season=excluded.tmdb_season,
                     episode_offset=excluded.episode_offset,
                     episode_span=excluded.episode_span,
                     state=excluded.state,
                     source=excluded.source,
                     evidence_json=excluded.evidence_json,
                     updated_at=excluded.updated_at""",
                (
                    alias_id, int(tmdb_id), media_kind, int(publisher_season),
                    candidate.tmdb_season, candidate.episode_offset,
                    candidate.episode_span, decision["state"], source, evidence,
                    now, now,
                ),
            )
        return dict(self.conn.execute(
            "SELECT * FROM season_alias WHERE id = ?", (alias_id,)
        ).fetchone())

    def set_applied(self, alias_id: str, applied: bool) -> Optional[Dict[str, Any]]:
        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """UPDATE season_alias
                      SET applied_at = ?, state = ?, updated_at = ?
                    WHERE id = ?""",
                (now if applied else None, "active" if applied else "pending", now, alias_id),
            )
        row = self.conn.execute(
            "SELECT * FROM season_alias WHERE id = ?", (alias_id,)
        ).fetchone()
        return dict(row) if row else None

    def reject(self, alias_id: str) -> Optional[Dict[str, Any]]:
        """人说这是错的。记成 rejected，探测作业不再覆盖它。"""

        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """UPDATE season_alias SET state = 'rejected', applied_at = NULL,
                       updated_at = ? WHERE id = ?""",
                (now, alias_id),
            )
        row = self.conn.execute(
            "SELECT * FROM season_alias WHERE id = ?", (alias_id,)
        ).fetchone()
        return dict(row) if row else None


def translate(
    aliases: Dict[int, Dict[str, Any]], season: int, episode: int
) -> Optional[Tuple[int, int]]:
    """发布组坐标 → TMDB 坐标。没有映射、或者集号越界，就返回 None。"""

    alias = aliases.get(int(season))
    if not alias:
        return None
    span = alias.get("episode_span")
    if span and int(episode) > int(span):
        return None
    return int(alias["tmdb_season"]), int(alias["episode_offset"]) + int(episode)


def translate_groups(
    groups: Sequence[Dict[str, Any]], aliases: Dict[int, Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """把一份资源的季集覆盖整体翻译到 TMDB 坐标。

    没有映射的季原样放行——翻译不了就保持现状，全程零回归。

    整季包是个例外：它不写集号，直接说「第 3 季都在这」。翻译成 TMDB 之后不能
    再叫「整季」——发布组的第 3 季只是 TMDB 第 1 季里的 59 集，说成整季就等于
    替另外 141 集打了包票。别名带着这一段有多少集时，把它摊成那几集；不知道有
    多少集就整条丢掉，宁可少认也不能虚报。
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
        span = alias.get("episode_span")
        if not episodes:
            if not span:
                continue
            episodes = list(range(1, int(span) + 1))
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
    aliases: Dict[int, Dict[str, Any]], season: int, episode: int
) -> List[Tuple[int, int]]:
    """TMDB 坐标 → 发布组可能写成的样子。一集可能落在不止一个别名里。"""

    found = []
    for publisher_season, alias in aliases.items():
        if int(alias["tmdb_season"]) != int(season):
            continue
        publisher_episode = int(episode) - int(alias["episode_offset"])
        if publisher_episode <= 0:
            continue
        span = alias.get("episode_span")
        if span and publisher_episode > int(span):
            continue
        found.append((int(publisher_season), publisher_episode))
    return found

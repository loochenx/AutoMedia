"""发布组的季号翻译成 TMDB 的坐标。

两套编号并存是常态，而且写法不止一种：

* **季内重编号**：一念永恒的 ``S03E01`` 是 TMDB 的 ``S01E107``（偏移 +106）。
* **季标签 + 连续集号**：沧元图的 ``S02E63`` 就是 TMDB 的第 63 集（偏移 0），
  季标签只是装饰——它 TMDB 上只有 101 集单季，而资源已经写到 ``S03E66``。
* **整部剧当第一季**：``S01E107`` 一路排下去，而 TMDB 分了好几季。这时候一个
  发布组季号要**分段**——第 1–15 集在 TMDB 第 1 季，第 16–30 集在第 2 季。

所以一条对照由若干 ``AliasSegment`` 组成，每段管一截发布组集号。前两种写法只是
「一段」的特例。

**本订阅的剧集组是它自己的第二套编号，不是推算。** 剧集组是 TMDB 条目自带的分季
方式，段序号就是那套编号的季号：《一念永恒》唯一的「分季」组里第 3 段「质子篇」
从 S01E107 起，发布组的 S03E01 就是它。一部剧只认**一个**组、整组生效，不跨组拼
季——TMDB 上的组是用户建的，《凡人修仙传》有 9 个，S03E01 在两个「分季」组里分别
落在 E47 和 E73。自动选择的组仍须有至少两个不同集号的资源日期证据；只有一个组也不能
直接证明发布组采用它的编号。人明确选择的组按确认范围使用。选择记在 ``season_alias_rule``，人可以换组或关掉。

剧集组覆盖不到的季号走后备：「季标签只是装饰」「全剧连续编号」两种规律（也记在
本订阅名下），加上同族条目，**判据是日期**：把资源里最大的那个集号按候选翻成
TMDB 集号，看它的播出日期和资源的发布日期差几天。对得上的那个候选才是真的。

**本订阅自己的说法优先。** 同族条目算出的落点和本订阅已生效的别名一模一样时，别名
留在本订阅名下，那个条目记进 ``sameAs``——它不占季号，界面上说「与本订阅剧集组
一致」。

**自动结论必须有界。** ``decide`` 给出 ``active`` 的条件是「至少两个不同集号、每条证据都在 7 天内，
且没有第二个说得通的方案」——那句话的意思正是「不需要人再判断」，所以 ``record`` 连
``applied_at`` 一起写。判不死的记成 ``pending``：它是一个**失败结论**，不是等人点头
的中间态，覆盖一个字节都不动，出口只有重新映射。

自动结果只应用于原来源明确声明的集号，不外推整季；来源指纹或相关播出日期变化即失效。

护栏认的是**人的决定**（``applied_by='user'`` 或 ``rejected``），不是「谁先写的」。
机器自己的判定必须能被新证据刷新，否则「重新映射」在最需要它的时候失灵。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.domain import normalize_title
from app.services.episode_evidence import ALIAS_POLICY_VERSION, origin_fingerprint

logger = logging.getLogger(__name__)

# 最优候选的每一条证据都要落在 7 天内：发布组压制、上传总比播出晚一点，但不会
# 晚上一周。次优候选必须差过 30 天才算「分得开」——两个候选都说得通的时候，
# 挑一个出来是猜，不是判。
_MATCH_TOLERANCE_DAYS = 7
_RUNNER_UP_MARGIN_DAYS = 30
_MIN_EVIDENCE = 2

DECORATION_LABEL = "季标签只是装饰，集号直接就是 TMDB 集号"
DECORATION_BASIS = "季标签只是装饰"
ABSOLUTE_BASIS = "全剧连续编号"
GROUP_BASIS_PREFIX = "TMDB 剧集组"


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
    """一个候选方案：发布组的第 N 季拆成这几段，各自落到哪。

    ``source_tmdb_id`` 是**出处**，不是落点：候选由同族的另一个 TMDB 条目算出来
    时记下它是谁给的，好在界面上说人话。段里的坐标从头到尾都是订阅自己那个号的。
    """

    segments: Tuple[AliasSegment, ...]
    label: str
    source_tmdb_id: Optional[int] = None
    # 本订阅名下的别名凭什么成立，一句短语（「TMDB 剧集组「分季」」「季标签只是
    # 装饰」）。界面上本订阅那一行照它写依据；同族候选不用它，出处就是依据。
    basis: str = field(default="", compare=False)

    @classmethod
    def plain(
        cls,
        tmdb_season: int,
        episode_offset: int,
        episode_span: Optional[int],
        label: str,
        source_tmdb_id: Optional[int] = None,
        basis: str = "",
    ) -> "AliasCandidate":
        """整季一段、从发布组第 1 集数起——绝大多数对照都是这个形状。"""

        return cls(
            (AliasSegment(1, episode_span, tmdb_season, episode_offset),),
            label, source_tmdb_id, basis,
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
        basis=ABSOLUTE_BASIS,
    )


# 同族条目的标记：TMDB 把一部剧拆成好几条的时候，多出来的那几条几乎都在名字里
# 写着自己是什么——「年番」「合集篇」「Ⅱ」「第2季」。它是**换了主名的兄弟**唯一
# 认得出来的凭据（《斩神 第2季》的名字里没有「斩神之凡尘神域」）。
_FAMILY_MARKER_RE = re.compile(
    r"(年番|合集篇|总集篇|剧场版|前传|后传|番外篇?|外传|特别篇|OVA"
    r"|第\s*[0-9一二三四五六七八九十]+\s*(?:季|部|篇)"
    r"|[ⅡⅢⅣⅤ]|\bI{2,3}\b|\bSeason\s*\d+\b)",
    re.IGNORECASE,
)
_FAMILY_PREFIX_MIN = 2
_CONTINUATION_MARKER_RE = re.compile(
    r"(年番|第\s*[0-9一二三四五六七八九十]+\s*(?:季|部)"
    r"|[ⅡⅢⅣⅤ]|\bI{2,3}\b|\bSeason\s*\d+\b)",
    re.IGNORECASE,
)


def family_marker(title: str) -> str:
    """标题里那个「我是外传/第二季」的记号，没有就是空串。"""

    match = _FAMILY_MARKER_RE.search(str(title or ""))
    return match.group(1) if match else ""


def counts_the_same_episodes(marker: str) -> bool:
    """这个记号说的是「同一批集」，还是「另编一套号」。

    拿播出日期去对撞，前提是两边的「一集」指同一段片子。**合集篇、总集篇、剧场版、
    特别篇、OVA 把好几集压成一集，前传、后传、番外、外传干脆是另一个故事**——它们的
    集号和订阅这个号的集号没有对应关系，日期对上了也只是同一天播而已。

    这不是理论顾虑。292312《完美世界合集篇》TMDB 上只有 3 集有播出日期
    （2024-02-10 / 17 / 24），而《完美世界》本身是周更，S01E149/150/151 正好是这三个
    周六——于是日期对撞算出「发布组 E1 = S01E149」，一个纯属两边都周更的巧合。
    同理 326835《斩神合集篇》能算出个整整齐齐的 offset=1，也是错的。

    ``年番``、``第 N 季``、``Ⅱ``、``Season N`` 不一样：它们是同一部剧的某一季被 TMDB
    单独记了一条，一集就是一集。**只有这些（外加同名重复条目）配当日期表。**
    """

    return bool(_CONTINUATION_MARKER_RE.search(str(marker or "")))


def sibling_relation(
    own_titles: Sequence[str], title: str, original_title: Optional[str] = None,
) -> Optional[str]:
    """TMDB 搜出来的这一条，和订阅是什么关系。

    返回 ``"duplicate"``（同名重复条目）、``"sibling"``（同族的另一条），或者
    ``None``（不相干）。**重复条目必须单独认出来**：331477 一念永恒、318729
    凡人修仙传的名字和订阅一模一样，拿它当「已知兄弟」去拦截等于把订阅自己封死。

    同族的判据有两条。一条是**订阅名要落在开头**：中文剧名把系列名写在前、限定
    词写在后（合集篇 / 年番 / Ⅱ / ：虚天战纪），所以「完美世界合集篇」算，
    「丈夫的完美世界」不算。这里必须是前缀而不是子串——真去搜一遍就知道，
    ``遮天`` 搜回来 14 条里有素手遮天、黑手遮天、豪气遮天、弹指遮天、一叶遮天、
    重生之医手遮天，全是**名字凑巧结尾相同的别的剧**，子串会把它们一并收进来。

    另一条是给**换了主名**的兄弟留的（《斩神 第2季》之于《斩神之凡尘神域》）：
    共享前缀加同族标记。标记是必需的，光有两字前缀太松。

    反过来，撞名的别的剧该不该拦，是另一件事——本函数不管。搜索结果本来也列不全
    它们，拿这份名单去当撞名黑名单等于给人一个补不齐的保证。
    """

    own = [normalize_title(value) for value in own_titles]
    own = [value for value in own if value]
    if not own:
        return None
    marker = family_marker(title) or family_marker(original_title or "")
    for candidate in (title, original_title):
        normalized = normalize_title(str(candidate or ""))
        if not normalized:
            continue
        if normalized in own:
            return "duplicate"
        for value in own:
            if normalized.startswith(value) or value.startswith(normalized):
                return "sibling"
            if marker and len(_shared_prefix(value, normalized)) >= _FAMILY_PREFIX_MIN:
                return "sibling"
    return None


def _shared_prefix(left: str, right: str) -> str:
    length = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        length += 1
    return left[:length]


def _nearby_dates(air_date: str, tolerance: int) -> List[str]:
    """精确日期优先，再按容差往两边各让一天：跨时区、分地区排期会差这一天。"""

    try:
        anchor = date.fromisoformat(str(air_date)[:10])
    except ValueError:
        return []
    shifts = [0]
    for step in range(1, tolerance + 1):
        shifts.extend((-step, step))
    return [(anchor + timedelta(days=shift)).isoformat() for shift in shifts]


_SIBLING_DATE_TOLERANCE = 1


def seasons_json(seasons: Any) -> Optional[str]:
    """同族条目的季集结构，形状照 ``media_details`` 的 ``seasons``。

    拿不到就返回 None——写空列表和写 NULL 是两回事：前者说「这条剧一季都没有」，
    后者说「还没查过」，界面上一个显示「共 0 季」一个显示「季数未知」。
    """

    rows = []
    for item in seasons or []:
        if not isinstance(item, dict):
            continue
        season = int(item.get("season") or item.get("season_number") or 0)
        count = int(item.get("episodeCount") or item.get("episode_count") or 0)
        if season > 0:
            rows.append({"season": season, "episodeCount": count})
    if not rows:
        return None
    rows.sort(key=lambda row: row["season"])
    return json.dumps(rows, ensure_ascii=False)


def sibling_seasons(value: Optional[str]) -> List[Dict[str, int]]:
    """读回季集结构。写坏了就当没查过，别让整个弹窗为一列 JSON 打不开。"""

    try:
        rows = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [
        {"season": int(row["season"]), "episodeCount": int(row.get("episodeCount") or 0)}
        for row in rows
        if isinstance(row, dict) and int(row.get("season") or 0) > 0
    ]


def sibling_candidates(
    sibling_episodes: Sequence[Dict[str, Any]],
    own_air_dates: Dict[Tuple[int, int], str],
    sibling_title: str,
    sibling_tmdb_id: int,
) -> List[AliasCandidate]:
    """``sibling_season_candidates`` 的薄封装：只要候选，不要季号。

    自动探测那一头把所有候选丢进 ``score_candidates`` 一起排名次，季号在那里没有
    用处（它只编在 label 里）。人工「映射到订阅」要拿季号当 ``publisher_season``，
    所以两个口子分开，对撞的算法只有一份。
    """

    return [candidate for _, candidate in sibling_season_candidates(
        sibling_episodes, own_air_dates, sibling_title, sibling_tmdb_id,
    )]


def sibling_season_candidates(
    sibling_episodes: Sequence[Dict[str, Any]],
    own_air_dates: Dict[Tuple[int, int], str],
    sibling_title: str,
    sibling_tmdb_id: int,
) -> List[Tuple[int, AliasCandidate]]:
    """拿同族条目的播出日期，去和订阅这个号自己的日期表对撞。

    同一天播出的两集就是同一集。发布组按兄弟条目的集号写（「斩神 第2季 E03」写的
    是 326935 的第 3 集），所以**兄弟条目的季内集号就是发布组集号**，对撞出来的
    就是「发布组集号 → 本号坐标」——和剧集组给的候选完全同形，直接进现有的评分。

    落点始终在本号里。兄弟条目有而本号没有的集，这里对不上，也就不会造出一个本号
    根本没有的坐标——「只当翻译词典」这条边界就落在这。
    """

    by_date: Dict[str, List[Tuple[int, int]]] = {}
    for (season, episode), air_date in own_air_dates.items():
        by_date.setdefault(str(air_date)[:10], []).append((season, episode))
    for pairs in by_date.values():
        pairs.sort()
    by_season: Dict[int, List[Dict[str, Any]]] = {}
    # 一季的集号从哪开始，得看**没被日期过滤掉**的全部集：331477 的第 2 季在 TMDB
    # 上编的是 E53–E106（第 1 季 1–52 之后接着数），而第 3、4 季又各自从 E1 重来。
    # 这个下界是 _sibling_segments 往回接时的止步线，缺了它，一段 offset 恰好为 0
    # 的连续编号季会被一路接回第 1 集，把上一季的地盘也划进来。
    season_floor: Dict[int, int] = {}
    for row in sibling_episodes:
        episode = int(row.get("episode") or 0)
        if episode <= 0:
            continue
        season = int(row.get("season") or 1)
        season_floor[season] = min(season_floor.get(season, episode), episode)
        if not row.get("air_date"):
            continue
        by_season.setdefault(season, []).append(row)
    candidates: List[Tuple[int, AliasCandidate]] = []
    for sibling_season in sorted(by_season):
        segments = _sibling_segments(
            sorted(by_season[sibling_season], key=lambda row: int(row["episode"])),
            by_date,
            own_air_dates,
            season_floor.get(sibling_season, 1),
        )
        if not segments:
            continue
        head = segments[0]
        landing = f"S{head.tmdb_season:02d}E{head.episode_offset + head.publisher_from:02d}"
        season_note = f"第 {sibling_season} 季" if len(by_season) > 1 else ""
        candidates.append((sibling_season, AliasCandidate(
            tuple(segments),
            f"同族条目《{sibling_title}》({sibling_tmdb_id}){season_note}"
            f"的第 {head.publisher_from} 集，按播出日期对到本条目 {landing}",
            sibling_tmdb_id,
        )))
    return candidates


def _sibling_segments(
    episodes: Sequence[Dict[str, Any]],
    by_date: Dict[str, List[Tuple[int, int]]],
    own_air_dates: Dict[Tuple[int, int], str],
    season_floor: int = 1,
) -> List[AliasSegment]:
    """一季兄弟条目对撞出来的分段：季号与偏移一路不变的才算同一段。

    一段至少要对上 ``_MIN_EVIDENCE`` 集。日期撞上一集靠巧合还说得过去，连着两集
    同季同偏移就不是巧合了。

    ``season_floor`` 是这一季在兄弟条目里的头一集集号——往回接不许越过它。
    """

    runs: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for row in episodes:
        number = int(row["episode"])
        options = [
            pair
            for shifted in _nearby_dates(str(row["air_date"]), _SIBLING_DATE_TOLERANCE)
            for pair in by_date.get(shifted, [])
        ]
        if not options:
            continue
        # 同一天播好几集（整季一次性放出）时，先认能接上当前这一段的那个：
        # 换一个就等于凭空断一次段。**开头那一集没有「当前段」可接，只能先认头一个**，
        # 猜错了它就自己成一段短的被 _MIN_EVIDENCE 丢掉——少一集，不会错一段。
        # 326935《斩神 第2季》就是这样：E1 撞上 259231 首播日的三集，认了 S02E01，
        # E2 却对到 S02E04，于是真正的那段从 E2 起算。
        picked = next(
            (
                pair for pair in options
                if current
                and pair[0] == current["season"]
                and pair[1] - number == current["offset"]
            ),
            None,
        )
        if picked is None:
            picked = options[0]
            current = {
                "season": picked[0],
                "offset": picked[1] - number,
                "first": number,
                "last": number,
                "count": 1,
            }
            runs.append(current)
            continue
        assert current is not None
        current["last"] = number
        current["count"] += 1
    segments: List[AliasSegment] = []
    for index, run in enumerate(runs):
        if run["count"] < _MIN_EVIDENCE:
            continue
        first = int(run["first"])
        if index == 0:
            # 头几集的日期缺了不算断档——偏移一路没变，往回数得到的坐标本号里
            # 确实存在，就把这一段接到这一季的头一集。**止步线是这一季自己的起点，
            # 不是 1**：331477 的第 2 季编号从 E53 起、偏移又恰好是 0，一路接回第 1
            # 集就等于宣称「发布组第 2 季第 5 集 = 本订阅第 5 集」，而那明明是第 1
            # 季的地盘。翻不动只是停下等人，翻错了是再转一次 8.5 GB。
            while (
                first > season_floor
                and (run["season"], run["offset"] + first - 1) in own_air_dates
            ):
                first -= 1
        segments.append(
            AliasSegment(first, int(run["last"]) - first + 1, run["season"], run["offset"])
        )
    return segments


def candidate_landing(candidate: AliasCandidate) -> Tuple[Tuple[int, int], ...]:
    """一个候选的落点：每段翻到哪一季、偏移多少。段长不算在内。"""

    return tuple(
        (segment.tmdb_season, segment.episode_offset) for segment in candidate.segments
    )


def candidate_offsets(
    groups: Sequence[Dict[str, Any]],
    publisher_season: int,
    season_lengths: Sequence[Tuple[int, int]] = (),
    siblings: Sequence[AliasCandidate] = (),
) -> List[AliasCandidate]:
    """两种规律、同族条目，外加（给了的话）剧集组的各段，一起当候选让日期去挑。

    探测作业走后备这一步时 ``groups`` 传空：剧集组已经作为整组规则先用过了，再把
    各段拆开逐季挑，就回到了跨组拼季的老路。

    本订阅自己的两种规律排在同族条目前面：落点一样时留下的是本订阅的说法——同一套
    编号，没必要记到别人名下。
    """

    candidates = [
        AliasCandidate.plain(1, 0, None, DECORATION_LABEL, basis=DECORATION_BASIS)
    ]
    # 认「落点」不认段长：偏移相同的两个候选只是同一条换算规则的宽窄写法，
    # 窄的那个只会少认几条证据，留着它反而给次优判据添噪音。
    seen = {candidate_landing(candidates[0])}
    absolute = _absolute_candidate(season_lengths)
    if absolute is not None and candidate_landing(absolute) not in seen:
        seen.add(candidate_landing(absolute))
        candidates.append(absolute)
    for sibling in siblings:
        if candidate_landing(sibling) in seen:
            continue
        seen.add(candidate_landing(sibling))
        candidates.append(sibling)
    for group in groups:
        episodes = [item for item in group.get("episodes") or [] if item.get("episode")]
        if not episodes:
            continue
        first = episodes[0]
        season = int(first.get("season") or 1)
        offset = int(first.get("episode") or 1) - 1
        candidate = AliasCandidate.plain(season, offset, len(episodes), "")
        if candidate_landing(candidate) in seen:
            continue
        seen.add(candidate_landing(candidate))
        order = int(group.get("order") or 0)
        name = str(group.get("name") or "").strip()
        label = f"剧集组第 {order} 段" + (f"「{name}」" if name else "")
        if order == publisher_season:
            label += "（段序号与资源里的季号一致）"
        candidates.append(AliasCandidate(candidate.segments, label, basis=GROUP_BASIS_PREFIX))
    return candidates


def identity_mapping(publisher_season: int, candidate: AliasCandidate) -> bool:
    """这条映射说的是「原样照抄」吗。

    每一段都落在同名同号的季、偏移为 0，就是说发布组第 N 集就是本订阅第 N 季
    第 N 集——两边编号本来一致，记下来只会添一行永远不改变任何坐标的东西。
    """

    return all(
        segment.episode_offset == 0 and segment.tmdb_season == publisher_season
        for segment in candidate.segments
    )


def usable_groups(groups: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """有内容的剧集组。《吞噬星空》的「七季」组七段全空，《沧元图》的「人物篇」一集
    都没有——它们给不出任何编号，算不上一套命名。"""

    return [
        group for group in groups
        if any(segment.get("episodes") for segment in group.get("segments") or [])
    ]


def group_candidate(
    group: Dict[str, Any], publisher_season: int,
) -> Optional[AliasCandidate]:
    """剧集组这套编号里的第 N 季：段序号为 N 的那一段，首集在 TMDB 本体的坐标减一
    就是偏移。没有这一段、或这一段是空的，这个组就管不到这个季号。"""

    segment = next(
        (
            item for item in group.get("segments") or []
            if int(item.get("order") or 0) == int(publisher_season)
        ),
        None,
    )
    if not segment:
        return None
    episodes = [item for item in segment.get("episodes") or [] if item.get("episode")]
    if not episodes:
        return None
    first = episodes[0]
    group_name = str(group.get("name") or "").strip()
    segment_name = str(segment.get("name") or "").strip()
    return AliasCandidate.plain(
        int(first.get("season") or 1),
        int(first.get("episode") or 1) - 1,
        len(episodes),
        f"剧集组「{group_name}」第 {publisher_season} 段"
        + (f"「{segment_name}」" if segment_name else ""),
        basis=f"{GROUP_BASIS_PREFIX}「{group_name}」",
    )


def choose_group(
    groups: Sequence[Dict[str, Any]],
    seasons: Sequence[int],
    evidence_by_season: Mapping[int, Sequence[Dict[str, Any]]],
    air_dates: Dict[Tuple[int, int], str],
) -> Tuple[Optional[Dict[str, Any]], str]:
    """这部剧该认哪个剧集组。返回（组，理由）；挑不出来组为空，理由照样给。

    只有一个非空组就是它——那是这个 TMDB 条目唯一的第二套编号，没什么可挑的。

    好几个时，一个组要「对得上」：它管得到的待翻译季号里，至少 ``_MIN_EVIDENCE``
    份资源能对上日期，且每一条都在 7 天内。对得上的恰好一个才用它。两个组在这些
    季号上翻出来一模一样时只算一个（「分季(IMDB)」和「形式分季」的 S02 都从 E22
    起），真正分得开的两个都对得上，就是分不开——不替人猜。
    """

    usable = usable_groups(groups)
    if not usable:
        return None, ""
    if len(usable) == 1:
        return usable[0], "只有这一个剧集组"
    fitting: List[Dict[str, Any]] = []
    seen = set()
    for group in usable:
        pairs = [
            (season, candidate) for season in seasons
            for candidate in [group_candidate(group, season)]
            if candidate is not None and not identity_mapping(season, candidate)
        ]
        if not pairs:
            continue
        signature = tuple((season, candidate_landing(candidate)) for season, candidate in pairs)
        if signature in seen:
            continue
        seen.add(signature)
        days = [
            match["days"]
            for season, candidate in pairs
            for scored in score_candidates(
                [candidate], evidence_by_season.get(season) or [], air_dates,
            )
            for match in scored["matches"]
        ]
        if len(days) >= _MIN_EVIDENCE and max(days) <= _MATCH_TOLERANCE_DAYS:
            fitting.append(group)
    names = "和".join(f"「{str(group.get('name') or '').strip()}」" for group in fitting[:2])
    if len(fitting) == 1:
        return fitting[0], f"资源的发布日期和剧集组{names}逐条对上"
    if not fitting:
        return None, "没有哪个剧集组对得上资源的发布日期"
    return None, f"剧集组{names}都对得上资源的发布日期，分不开"


def rows_landing(rows: Sequence[Dict[str, Any]]) -> Tuple[Tuple[int, int], ...]:
    """库里一条对照（按段排好的几行）的落点，和 ``candidate_landing`` 同形好比较。"""

    ordered = sorted(rows, key=lambda row: int(row["publisher_episode_from"]))
    return tuple((int(row["tmdb_season"]), int(row["episode_offset"])) for row in ordered)


def alias_evidence(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        data = json.loads(row.get("evidence_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def alias_same_as(row: Dict[str, Any]) -> List[int]:
    """哪些同族条目被人映射过、算出来和这条本订阅别名一模一样。"""

    return [int(value) for value in alias_evidence(row).get("sameAs") or [] if value]


def alias_basis(row: Dict[str, Any]) -> Optional[str]:
    """本订阅名下一条别名的依据。同族条目名下的行不需要——出处就是依据。

    v71 之前写下的行证据里没有 ``basis``，按 label 的开头认回来：剧集组的 label
    从前不带组名，只能说到「TMDB 剧集组」为止，下次重新探测就补上了。
    """

    if row.get("source_tmdb_id"):
        return None
    evidence = alias_evidence(row)
    if evidence.get("basis"):
        return str(evidence["basis"])
    label = str(evidence.get("label") or "")
    if label.startswith("剧集组"):
        return GROUP_BASIS_PREFIX
    if label.startswith("季标签只是装饰"):
        return DECORATION_BASIS
    if label.startswith("集号是全剧连续编号"):
        return ABSOLUTE_BASIS
    return None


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
                "originId": row.get("origin_id"),
                "originFingerprint": row.get("fingerprint"),
                "publisherEpisodes": episodes,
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
    if len({match["publisherEpisode"] for match in winner["matches"]}) < _MIN_EVIDENCE:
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
                      episode_offset, episode_span, source, applied_by, evidence_json
                 FROM season_alias
                WHERE tmdb_id = ? AND media_kind = ? AND state = 'active'
                  AND applied_at IS NOT NULL
                ORDER BY publisher_season, publisher_episode_from""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        # A heuristic is evidence for this origin's explicit numbers only.
        # Formal episode-group and human decisions retain their bounded rules.
        origin_ids = {str(match.get("originId")) for row in rows
                      for match in alias_evidence(dict(row)).get("matches", []) if match.get("originId")}
        origins = {}
        for start in range(0, len(origin_ids), 400):
            page = sorted(origin_ids)[start:start + 400]
            origins.update({str(r["id"]): origin_fingerprint(dict(r)) for r in self.conn.execute(
                "SELECT id,title,work_title,published_at,observed_coverage_json,structured_works_json,structured_season,structured_episodes_json FROM resource_origin WHERE id IN ("
                + ",".join("?" for _ in page) + ") AND enabled=1", page)})
        applied: Dict[int, List[Dict[str, Any]]] = {}
        dates = {(int(r["season"]), int(r["episode"])): r["air_date"] for r in self.conn.execute(
            "SELECT season,episode,air_date FROM tmdb_episode_cache WHERE tmdb_id=?", (tmdb_id,))}
        for row in rows:
            value = dict(row)
            evidence = alias_evidence(value)
            if row["applied_by"] != "user":
                if evidence.get("policyVersion") != ALIAS_POLICY_VERSION:
                    continue
                segment = AliasSegment(int(row["publisher_episode_from"]), row["episode_span"],
                                       int(row["tmdb_season"]), int(row["episode_offset"]))
                for match in evidence.get("matches", []):
                    origin = str(match.get("originId") or "")
                    if not origin or origins.get(origin) != match.get("originFingerprint"):
                        continue
                    if dates.get((int(match["tmdbSeason"]), int(match["tmdbEpisode"]))) != match.get("airDate"):
                        continue
                    numbers = sorted({int(number) for number in match.get("publisherEpisodes", []) if segment.contains(int(number))})
                    runs: List[List[int]] = []
                    for number in numbers:
                        if not runs or number != runs[-1][-1] + 1:
                            runs.append([])
                        runs[-1].append(number)
                    for run in runs:
                        applied.setdefault(int(row["publisher_season"]), []).append({
                            **value, "publisher_episode_from": run[0], "episode_span": len(run), "origin_id": origin})
            elif row["episode_span"]:
                applied.setdefault(int(row["publisher_season"]), []).append(value)
            elif row["applied_by"] == "user":
                end = max((ep - int(row["episode_offset"]) for s, ep in dates if s == row["tmdb_season"]), default=0)
                if end >= row["publisher_episode_from"]:
                    applied.setdefault(int(row["publisher_season"]), []).append({**value,
                        "episode_span": end - int(row["publisher_episode_from"]) + 1})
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
        applied_by: str = "auto",
    ) -> List[Dict[str, Any]]:
        """写下判定结果，一段一行。**人处理过的不覆盖**——人说了算。

        判定是 ``active`` 就连 ``applied_at`` 一起写，当场生效：那一档的定义就是
        「没有第二个说得通的方案」，判完再问一遍人，等于把已经做出的判断作废。
        ``pending`` 两列都留空——**包括把上一轮自动生效的行撤回**，编号又说不准了，
        资源库的覆盖就该跟着退回去。

        ``applied_by`` 记的是谁决定的：``user`` 是人指着一个 TMDB 条目说「按它来」，
        ``auto`` 是判据自己判死的。护栏只认前者，所以机器的判定可以被新证据刷新。

        人自己写的时候护栏更窄：只让着人**对别的条目**做过的决定。机器判的、这个
        条目自己被否决过或映射过的，正是这一次「映射到订阅 / 重新映射」要推翻的
        东西——挡着它，这个按钮就成了死路。

        **落点一模一样不算推翻。** 已经生效的对照和这一次算出来的翻译完全相同时：

        * 本订阅自己的规则（剧集组、两种规律）接过来，原来是人映射的同族条目记进
          ``sameAs``——同一套编号记在本订阅名下，人那次映射也没丢，``release`` 时还给它。
        * 同族条目碰上本订阅名下的，一行不写；是人点的映射，就把这个条目记进
          ``sameAs``，界面上它说「与本订阅剧集组一致」。
        """

        candidate: AliasCandidate = decision["candidate"]
        if applied_by == "auto":
            proven = {int(number) for match in decision.get("matches", [])
                      if match.get("originId") and match.get("originFingerprint")
                      for number in match.get("publisherEpisodes", [])}
            segments: List[AliasSegment] = []
            for segment in candidate.segments:
                runs: List[List[int]] = []
                for number in sorted(n for n in proven if segment.contains(n)):
                    if not runs or number != runs[-1][-1] + 1:
                        runs.append([])
                    runs[-1].append(number)
                segments.extend(AliasSegment(run[0], len(run), segment.tmdb_season, segment.episode_offset) for run in runs)
            if not segments:
                return self.segments_for(tmdb_id, publisher_season, media_kind)
            candidate = AliasCandidate(tuple(segments), candidate.label, candidate.source_tmdb_id, candidate.basis)
        now = datetime.now().isoformat()
        existing = self.segments_for(tmdb_id, publisher_season, media_kind)
        own = not candidate.source_tmdb_id
        coincide = bool(existing) and all(
            row["state"] == "active" and row["applied_at"] for row in existing
        ) and bool(self.applied_map(tmdb_id, media_kind).get(publisher_season)) and sorted(
            (int(row["publisher_episode_from"]), int(row["tmdb_season"]), int(row["episode_offset"]), row["episode_span"] or 0)
            for row in existing
        ) == sorted((segment.publisher_from, segment.tmdb_season, segment.episode_offset, segment.episode_span or 0)
                    for segment in candidate.segments)
        owner = existing[0]["source_tmdb_id"] if existing else None
        same_as = alias_same_as(existing[0]) if existing else []
        if coincide and not owner and not own:
            if applied_by == "user" and int(candidate.source_tmdb_id or 0) not in same_as:
                self._set_same_as(existing, same_as + [int(candidate.source_tmdb_id or 0)], now)
                return self.segments_for(tmdb_id, publisher_season, media_kind)
            return existing
        if coincide and own:
            # 接过来：人映射过的那个条目不能凭空消失。
            if owner and existing[0]["applied_by"] == "user" and int(owner) not in same_as:
                same_as = same_as + [int(owner)]
            if not owner and existing[0]["applied_by"] == "user":
                applied_by = "user"
        else:
            # 护栏认人的决定，不认「谁先写的」：``rejected`` 是人的否决，
            # ``applied_by='user'`` 是人指定的出处，``sameAs`` 里是人映射过的同族条目。
            # 自动生效的行不在其中——它得让位给新证据，那正是「重新探测」这条出口
            # 能走通的前提。
            if any(
                (row["state"] == "rejected" or row["applied_by"] == "user")
                and (
                    applied_by != "user"
                    or (row["source_tmdb_id"] or None) != (candidate.source_tmdb_id or None)
                )
                for row in existing
            ) or (
                same_as
                and (applied_by != "user" or candidate.source_tmdb_id not in same_as)
            ):
                return existing
            same_as = []
        evidence = json.dumps({
            "policyVersion": ALIAS_POLICY_VERSION,
            "inputDigest": decision.get("inputDigest"),
            "reason": decision["reason"],
            "label": candidate.label,
            "basis": candidate.basis if own else "",
            "groupId": decision.get("groupId"),
            "sameAs": same_as,
            "matches": decision["matches"],
            "alternatives": decision["alternatives"],
        }, ensure_ascii=False)
        applied = now if decision["state"] == "active" else None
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
                        episode_span, state, source, source_tmdb_id,
                        evidence_json, applied_at, applied_by, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(previous["id"]) if previous else str(uuid.uuid4()),
                        int(tmdb_id), media_kind, int(publisher_season),
                        segment.publisher_from, segment.tmdb_season,
                        segment.episode_offset, segment.episode_span,
                        decision["state"],
                        "tmdb_sibling" if candidate.source_tmdb_id else source,
                        candidate.source_tmdb_id, evidence,
                        applied, applied_by if applied else None,
                        str(previous["created_at"]) if previous else now, now,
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
                       applied_by = NULL, updated_at = ?
                    WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
                (now, int(tmdb_id), media_kind, int(publisher_season)),
            )
        return self.segments_for(tmdb_id, publisher_season, media_kind)

    def _set_same_as(
        self, rows: Sequence[Dict[str, Any]], same_as: Sequence[int], now: str,
    ) -> None:
        with self.conn:
            for row in rows:
                evidence = alias_evidence(row)
                evidence["sameAs"] = list(same_as)
                self.conn.execute(
                    "UPDATE season_alias SET evidence_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(evidence, ensure_ascii=False), now, str(row["id"])),
                )

    def release(
        self, tmdb_id: int, publisher_season: int, media_kind: str = "tv"
    ) -> List[Dict[str, Any]]:
        """本订阅的剧集组不再管这个季号了（换了组、关掉了），撤下它派生的那条别名。

        人映射过、落点又恰好一致的同族条目（``sameAs``）当初是被本订阅接过去的，
        这时还给头一个：出处改回它，仍算人的决定。段长沿用剧集组那一版——两边落点
        一样，差的只是封顶在哪，人对那个条目点一次「重新映射」就按它自己的长度重算。
        没有可还的，就整条删掉，让后备的规律和同族条目重新去判。
        """

        rows = self.segments_for(tmdb_id, publisher_season, media_kind)
        live = [row for row in rows if row["state"] != "rejected"]
        if not live or live[0]["source_tmdb_id"]:
            return rows
        same_as = alias_same_as(live[0])
        now = datetime.now().isoformat()
        with self.conn:
            if not same_as:
                self.conn.execute(
                    """DELETE FROM season_alias
                        WHERE tmdb_id = ? AND media_kind = ? AND publisher_season = ?""",
                    (int(tmdb_id), media_kind, int(publisher_season)),
                )
            else:
                for row in live:
                    evidence = alias_evidence(row)
                    evidence.update({
                        "reason": f"人工指定按同族条目 ({same_as[0]}) 的编号映射",
                        "label": f"同族条目 ({same_as[0]})",
                        "basis": "",
                        "groupId": None,
                        "sameAs": same_as[1:],
                    })
                    self.conn.execute(
                        """UPDATE season_alias
                              SET source = 'tmdb_sibling', source_tmdb_id = ?,
                                  applied_by = 'user', evidence_json = ?, updated_at = ?
                            WHERE id = ?""",
                        (same_as[0], json.dumps(evidence, ensure_ascii=False), now,
                         str(row["id"])),
                    )
        return self.segments_for(tmdb_id, publisher_season, media_kind)


class AliasRuleStore:
    """``season_alias_rule``：这部剧认哪个剧集组当第二套编号，谁选的，为什么。

    ``groups_json`` 是上一次探测看到的非空剧集组（id、名字、集数），给界面摆选项用
    ——读接口不打 TMDB。``group_id`` 为空表示没用剧集组：挑不出来，或者人关掉了
    （``chosen_by='user'``）。人选过的，探测只照办，不再替人挑。
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def get(self, tmdb_id: int, media_kind: str = "tv") -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM season_alias_rule WHERE tmdb_id = ? AND media_kind = ?",
            (int(tmdb_id), media_kind),
        ).fetchone()
        return dict(row) if row else None

    def groups(self, tmdb_id: int, media_kind: str = "tv") -> List[Dict[str, Any]]:
        rule = self.get(tmdb_id, media_kind)
        try:
            value = json.loads((rule or {}).get("groups_json") or "[]")
        except (TypeError, ValueError):
            return []
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def save_groups(
        self, tmdb_id: int, groups: Sequence[Dict[str, Any]], media_kind: str = "tv",
    ) -> None:
        summary = json.dumps([
            {
                "id": str(group.get("id") or ""),
                "name": str(group.get("name") or "").strip(),
                "episodeCount": sum(
                    len(segment.get("episodes") or []) for segment in group.get("segments") or []
                ),
            }
            for group in groups
        ], ensure_ascii=False)
        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO season_alias_rule (tmdb_id, media_kind, groups_json, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(tmdb_id, media_kind)
                   DO UPDATE SET groups_json = excluded.groups_json,
                                 updated_at = excluded.updated_at""",
                (int(tmdb_id), media_kind, summary, now),
            )

    def choose(
        self,
        tmdb_id: int,
        group_id: Optional[str],
        chosen_by: str,
        reason: str,
        media_kind: str = "tv",
    ) -> None:
        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO season_alias_rule
                       (tmdb_id, media_kind, group_id, chosen_by, reason, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tmdb_id, media_kind)
                   DO UPDATE SET group_id = excluded.group_id,
                                 chosen_by = excluded.chosen_by,
                                 reason = excluded.reason,
                                 updated_at = excluded.updated_at""",
                (int(tmdb_id), media_kind, group_id, chosen_by, reason, now),
            )


class SiblingStore:
    """``tmdb_sibling`` 表：同一部剧在 TMDB 上的其它条目。

    名单由探测作业按订阅标题搜出来，**默认 ``blocked``**——发现一个兄弟不等于
    授权它往订阅里塞集号。放行是人点的，所以 :meth:`upsert_many` 重探时只刷新
    名字和日期，一个字都不碰状态。
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def list_for(self, tmdb_id: int, media_kind: str = "tv") -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM tmdb_sibling
                WHERE tmdb_id = ? AND media_kind = ?
                ORDER BY state, first_air_date, sibling_tmdb_id""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        return [dict(row) for row in rows]

    def upsert_many(
        self,
        tmdb_id: int,
        rows: Sequence[Dict[str, Any]],
        media_kind: str = "tv",
        source: str = "tmdb_search",
    ) -> int:
        """写下这一轮搜到的同族条目。已经在名单里的只刷新名字，状态归人管。

        唯一会被改写的是 ``source``，而且只朝一个方向：人手工粘过的条目从此算
        ``manual``，重探不会把它降回 ``tmdb_search``。粘一个已经在名单里的 ID 是
        有意义的动作——那是人在推翻启发式对它够不够格当日期表的判断。

        海报和季集结构**只在这一轮真拿到值时才覆盖**：搜索那条路给得出海报给不出
        季集结构，直接写 excluded 会把上一轮补拉的 ``seasons_json`` 冲成 NULL。
        """

        now = datetime.now().isoformat()
        added = 0
        with self.conn:
            for row in rows:
                sibling_id = int(row["sibling_tmdb_id"])
                if sibling_id == int(tmdb_id):
                    continue
                seasons = seasons_json(row.get("seasons"))
                poster = str(row.get("poster_path") or "") or None
                changed = self.conn.execute(
                    """UPDATE tmdb_sibling
                          SET title = ?, original_title = ?, first_air_date = ?,
                              marker = ?, updated_at = ?,
                              seasons_json = COALESCE(?, seasons_json),
                              poster_path = COALESCE(?, poster_path),
                              source = CASE WHEN ? = 'manual' THEN 'manual' ELSE source END
                        WHERE tmdb_id = ? AND media_kind = ? AND sibling_tmdb_id = ?""",
                    (
                        str(row.get("title") or ""), row.get("original_title"),
                        row.get("first_air_date"), row.get("marker") or "", now,
                        seasons, poster, source,
                        int(tmdb_id), media_kind, sibling_id,
                    ),
                ).rowcount
                if changed:
                    continue
                self.conn.execute(
                    """INSERT INTO tmdb_sibling
                       (id, tmdb_id, media_kind, sibling_tmdb_id, title,
                        original_title, first_air_date, marker, state, source,
                        seasons_json, poster_path, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()), int(tmdb_id), media_kind, sibling_id,
                        str(row.get("title") or ""), row.get("original_title"),
                        row.get("first_air_date"), row.get("marker") or "",
                        str(row.get("state") or "blocked"), source,
                        seasons, poster, now, now,
                    ),
                )
                added += 1
        return added

    def set_seasons(
        self,
        tmdb_id: int,
        sibling_tmdb_id: int,
        seasons: Sequence[Dict[str, Any]],
        media_kind: str = "tv",
    ) -> bool:
        """补写季集结构这一列，别的一个不碰。

        探测顺手拉过 ``media_details`` 的条目走这里把结构存下来——状态是人管的，
        名字上一轮已经写对了，这里只把「共几季、每季多少集」补上。
        """

        payload = seasons_json(seasons)
        if not payload:
            return False
        with self.conn:
            changed = self.conn.execute(
                """UPDATE tmdb_sibling SET seasons_json = ?, updated_at = ?
                    WHERE tmdb_id = ? AND media_kind = ? AND sibling_tmdb_id = ?""",
                (payload, datetime.now().isoformat(), int(tmdb_id), media_kind,
                 int(sibling_tmdb_id)),
            ).rowcount
        return bool(changed)

    def date_sources(
        self, tmdb_id: int, limit: int, media_kind: str = "tv"
    ) -> List[Dict[str, Any]]:
        """名单里**值得拉播出日期**的那几条，最像同族的排前面。

        名单是按「资源该不该绑」建的，比「集号对不对得上」宽得多，而且必然如此。
        ``遮天`` 搜回来的名单里有「遮天大帝」——不绑它是对的，拿它的播出日期去
        对撞就纯属噪音，还会占掉配额把真正有用的「遮天 年番」挤出去。

        够格当日期表的只有三种：**人手工粘进来的**（人指着说「这条就是」，比任何
        启发式都硬）、**说明自己是同一批集的**（见
        :func:`counts_the_same_episodes`）、以及**同名重复条目**（TMDB 里同一部剧的
        另一条记录，季划分常常和本号不一样，正好补得上）。
        """

        rows = self.conn.execute(
            """SELECT * FROM tmdb_sibling
                WHERE tmdb_id = ? AND media_kind = ?
                ORDER BY first_air_date, sibling_tmdb_id""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        picked: List[Dict[str, Any]] = []
        for rank in (
            lambda row: row["source"] == "manual",
            lambda row: counts_the_same_episodes(row["marker"]),
            lambda row: row["state"] == "duplicate",
        ):
            for row in rows:
                item = dict(row)
                if rank(row) and item not in picked:
                    picked.append(item)
        return picked[: int(limit)]

    def known_owners(self, media_kind: str = "tv") -> set:
        """已经搜过一轮同族条目、并且搜出东西来的那些号。

        对账循环拿它判「这部剧要不要排一次探测」，一句 SQL 顶 76 次单查。
        """

        return {
            int(row["tmdb_id"]) for row in self.conn.execute(
                "SELECT DISTINCT tmdb_id FROM tmdb_sibling WHERE media_kind = ?",
                (media_kind,),
            ).fetchall()
        }

    def set_state(
        self, tmdb_id: int, sibling_tmdb_id: int, state: str, media_kind: str = "tv"
    ) -> Optional[Dict[str, Any]]:
        now = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """UPDATE tmdb_sibling SET state = ?, updated_at = ?
                    WHERE tmdb_id = ? AND media_kind = ? AND sibling_tmdb_id = ?""",
                (state, now, int(tmdb_id), media_kind, int(sibling_tmdb_id)),
            )
        row = self.conn.execute(
            """SELECT * FROM tmdb_sibling
                WHERE tmdb_id = ? AND media_kind = ? AND sibling_tmdb_id = ?""",
            (int(tmdb_id), media_kind, int(sibling_tmdb_id)),
        ).fetchone()
        return dict(row) if row else None

    def blocking_titles(self, tmdb_id: int, media_kind: str = "tv") -> List[Dict[str, Any]]:
        """默认不绑的那些名字，归一化之后交给分类去比。

        **``duplicate`` 不在里面**：重复条目的名字和订阅一模一样，拿它当判别器
        等于把订阅自己封死。放行过的（``allowed``）当然也不在。
        """

        rows = self.conn.execute(
            """SELECT sibling_tmdb_id, title, original_title FROM tmdb_sibling
                WHERE tmdb_id = ? AND media_kind = ? AND state = 'blocked'""",
            (int(tmdb_id), media_kind),
        ).fetchall()
        blocking: List[Dict[str, Any]] = []
        seen: set = set()
        for row in rows:
            for value in (row["title"], row["original_title"]):
                normalized = normalize_title(str(value or ""))
                if not normalized or normalized in seen:
                    continue
                seen.add(normalized)
                blocking.append({
                    "normalized": normalized,
                    "title": str(row["title"] or ""),
                    "tmdbId": int(row["sibling_tmdb_id"]),
                })
        return blocking


def translate(
    aliases: Dict[int, List[Dict[str, Any]]], season: int, episode: int, *, origin_id: str | None = None
) -> Optional[Tuple[int, int]]:
    """发布组坐标 → TMDB 坐标。没有映射、或者集号落在所有分段之外，返回 None。"""

    for row in aliases.get(int(season)) or []:
        if row.get("origin_id") and row["origin_id"] != origin_id:
            continue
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
    groups: Sequence[Dict[str, Any]], aliases: Dict[int, List[Dict[str, Any]]], *, origin_id: str | None = None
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
            if str(group.get("coverageKind") or "") != "season_pack":
                # 「整季包」是标题自己说了「全 N 集」，摊平成那 N 集是照它说的办。
                # 只读出一个季号、集号是空的，说明的是「不知道有哪几集」——把它
                # 一样摊平，就等于替这一季的每一集打包票。2026-09-11 这么打过一次：
                # 一条第 4 季的单集资源被摊成 166–195，E175 的任务照着它转存，
                # 回来只有一个 08。本函数的规矩是宁可少认也不能虚报，这里按规矩丢掉。
                continue
            episodes = _alias_episode_reach(alias)
            if not episodes:
                continue
        mapped = [
            pair for pair in (translate(aliases, season, episode, origin_id=origin_id) for episode in episodes)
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
    aliases: Dict[int, List[Dict[str, Any]]], season: int, episode: int, *, origin_id: str | None = None, aggregate: bool = False
) -> List[Tuple[int, int]]:
    """TMDB 坐标 → 发布组可能写成的样子。一集可能落在不止一个别名里。"""

    found = []
    for publisher_season, rows in aliases.items():
        for row in rows:
            if row.get("origin_id") and not aggregate and row["origin_id"] != origin_id:
                continue
            segment = AliasSegment(
                int(row["publisher_episode_from"]),
                int(row["episode_span"]) if row.get("episode_span") else None,
                int(row["tmdb_season"]),
                int(row["episode_offset"]),
            )
            publisher_episode = segment.from_tmdb(int(season), int(episode))
            if publisher_episode is not None:
                found.append((int(publisher_season), publisher_episode))
    return sorted(set(found))

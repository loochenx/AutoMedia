"""Conservative title and offline-link parsing, without persistence or providers."""

import json
import re
import unicodedata
from dataclasses import replace
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence
from app.contracts.resources import (
    ED2K_LINK_PATTERN, MAGNET_LINK_PATTERN, ResourceCoverageGroup,
    ResourceStructure, ResourceWorkCoverage, download_link_filename, normalize_title,
)

PARSER_VERSION = 2


def claim_text(value: str) -> str:
    """Only media declarations contribute numbering, never links or credits."""
    text = unicodedata.normalize("NFKC", value or "")
    lines = []
    for line in text.splitlines():
        # A post can contain useful filenames after its synopsis. Remove the
        # metadata line itself instead of truncating the rest of the post.
        line = re.split(
            r"(?:评分|类型|题材|地区|语言|主演|简介|链接|访问码|提取码|投稿人|频道|投稿)\s*[:：]",
            line, maxsplit=1,
        )[0]
        lines.append(line)
    text = "\n".join(lines)
    text = _RESOURCE_URL_RE.sub(" ", text)
    return re.sub(r"(?<!\w)@[A-Za-z0-9_]+", " ", text)

_RESOURCE_SEASON_RE = re.compile(r"(?:\bs\s*0*(\d{1,2})\b|第\s*(\d{1,2})\s*季)", re.I)
_RESOURCE_SEASON_RANGE_RE = re.compile(
    r"\bs\s*0*(\d{1,2})\s*[-~至到]\s*s?\s*0*(\d{1,2})\b",
    re.I,
)
_RESOURCE_EPISODE_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9@])(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\s*[-~至到]\s*(?:e\s*)?0*(\d{1,3})(?![A-Za-z0-9])",
    re.I,
)
_RESOURCE_CHINESE_EPISODE_RANGE_RE = re.compile(
    r"第\s*0*(\d{1,3})\s*[-~至到]\s*0*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_UP_TO_EPISODE_RE = re.compile(
    r"(?:更|更新至|更新到|已更至|已更新至)\s*(?:第\s*)?0*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_URL_RE = re.compile(
    rf"https?://\S+|{ED2K_LINK_PATTERN}|{MAGNET_LINK_PATTERN}", re.I,
)
_RESOURCE_EPISODE_RE = re.compile(
    r"(?<![A-Za-z0-9@])(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\b|第\s*0*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_UNSEASONED_EPISODE_RE = re.compile(r"(?<![\d第])0*(\d{1,3})\s*[集话](?!全)")
_RESOURCE_CHINESE_SEASON_RE = re.compile(r"第\s*([一二三四五六七八九十]{1,3})\s*季")
_CHINESE_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}


def _chinese_number(value: str) -> Optional[int]:
    """Read a season number spelled out in Chinese, up to 九十九.

    Seasons never run high enough to need the full numeral grammar, so this
    covers 一..九, 十, and 十N / N十 / N十M only — anything else returns None
    rather than a guess.
    """

    if value in _CHINESE_DIGITS:
        return _CHINESE_DIGITS[value]
    if "十" not in value:
        return None
    head, _, tail = value.partition("十")
    if (head and head not in _CHINESE_DIGITS) or (tail and tail not in _CHINESE_DIGITS):
        return None
    return _CHINESE_DIGITS.get(head, 1) * 10 + _CHINESE_DIGITS.get(tail, 0)
# 字幕组的命名习惯和网盘帖完全是两套：季号从来不写，集号跟在破折号后面
# （``仙逆 Xian Ni - 153``）或者写成 ``EP155``。这两种写法一条都没被认出来，
# 所以从 nyaa 抓回来的更新在选源那里是不存在的——资源躺在库里，任务却停在
# 「等待资源」。只在常规写法一个集号都没给出时才拿它兜底。
# 破折号前面紧挨着数字的，是 ``4K 1-49`` 这样的集数范围，不是集号——把它读成
# 「只有第 49 集」会给一个整季包贴上单集的标签。范围写法交给上面的范围规则，
# 它认不出来就宁可留空，也好过标错。
_RESOURCE_ANIME_EPISODE_RE = re.compile(
    r"\bep\s*0*(\d{1,3})\b|(?<!\d)(?<!\d\s)[-–—]\s*0*(\d{1,3})\s*(?=[\[(]|$)",
    re.I,
)
# 破折号后面跟的三位数不一定是集号，画质标记也长这样。
_RESOURCE_ANIME_EPISODE_FALSE_FRIENDS = {240, 360, 480, 576, 720}
# 字幕组把每一段都装进方括号，集号就自己占一格：
# ``[GM-Team][国漫][一念永恒 第4季][Yi Nian Yong Heng 4th Season][2026][08][AVC][GB][1080P]``
# 上面那条动漫正则只认 ``ep08`` 和 ``片名 - 08 [``，认不出独占一格的 ``[08]``。
# 2026-09-11 的代价：这条单集资源只读出「第 4 季」，集号成了空，于是被当成
# 「第 4 季都在这」摊平成 166–195，E175 的任务照着它转存，回来只有一个 08。
# 四位数是年份、带字母的是画质和编码，都进不了这条正则；画质那几个三位数走
# 和上面同一份 false friends。
# 数字后面允许跟的只有完结标记，且不许跨出这一格：``[54 END]``、``[01-59 Fin]``、
# ``[12完]`` 都是集号。放宽成「任意几个非数字字符」就会把 ``[4K]`` 读成第 4 集、
# ``[10bit]`` 读成第 10 集、``[1-2季]`` 读成第 1 到 2 集——白名单挡的就是这些。
_RESOURCE_BRACKET_TAIL = r"\s*(?:fin|end|完结|完|终|集|话|話)?\s*"
_RESOURCE_BRACKET_EPISODE_RE = re.compile(
    r"\[\s*0*(\d{1,3})" + _RESOURCE_BRACKET_TAIL + r"\]", re.I
)
# 同一格里也可能写一段：``[50-52]``、``[01-59 Fin]``、``[45-49]``。范围必须先试
# ——``[01-59 Fin]`` 是货真价实的整季包，漏读成「只有季号」会被翻译层按「宁可少
# 认」丢掉，那就把对的也丢了。
_RESOURCE_BRACKET_EPISODE_RANGE_RE = re.compile(
    r"\[\s*0*(\d{1,3})\s*[-~至到]\s*0*(\d{1,3})" + _RESOURCE_BRACKET_TAIL + r"\]",
    re.I,
)


@lru_cache(maxsize=4096)
def bracket_episode_span(value: str) -> Optional[tuple[Optional[int], int, int]]:
    """A filename's bracketed episode claim, with no invented season."""
    text = unicodedata.normalize("NFKC", value or "")
    spans = [(int(m.group(1)), int(m.group(2)))
             for m in _RESOURCE_BRACKET_EPISODE_RANGE_RE.finditer(text)]
    spans.extend((int(m.group(1)), int(m.group(1)))
                 for m in _RESOURCE_BRACKET_EPISODE_RE.finditer(text)
                 if int(m.group(1)) not in _RESOURCE_ANIME_EPISODE_FALSE_FRIENDS)
    if len(spans) != 1 or not 0 < spans[0][0] <= spans[0][1] <= 999:
        return None
    seasons = {int(m.group(1) or m.group(2)) for m in _RESOURCE_SEASON_RE.finditer(text)}
    seasons.update(number for m in _RESOURCE_CHINESE_SEASON_RE.finditer(text)
                   if (number := _chinese_number(m.group(1))) is not None)
    if len(seasons) > 1:
        return None
    first, last = spans[0]
    return (next(iter(seasons)) if seasons else None), first, last


_FILE_EPISODE_CLAIM_RE = re.compile(
    r"s\s*\d+\s*[._ -]*e\s*\d+|\d+\s*x\s*\d+|"
    r"(?:^|[^a-z0-9])ep?\s*\d+|第\s*\d+\s*[集话]|"
    r"^\d{1,4}(?:[\s._\-\[\]()]|$)|[-–—]\s*\d+\s*(?=[\[(.]|$)|"
    r"\[\s*\d{1,3}(?:\s*[-~至到]\s*\d{1,3})?\s*(?:fin|end|完结|完|终|集|话|話)?\s*\]",
    re.I,
)


@lru_cache(maxsize=4096)
def file_episode_source(value: str) -> str:
    """Prefer a filename's episode claim over its enclosing pack's label."""
    source = unicodedata.normalize("NFKC", value or "")
    name = source.rsplit("/", 1)[-1]
    return name if _FILE_EPISODE_CLAIM_RE.search(name) else source
# 「更新至第259集」「全300集」这类长篇国漫、国剧一点都不少见，而 200 这个上限
# 一到就把整条覆盖丢掉。丢掉之后它并没有变保守：剩下的只有「第 1 季」那一条，
# 于是包被当成整季通配，第 275 集也照样匹配得上——一个写着「更新至第259集」的
# 包，被拿去收它根本没有的那几集。上限只该拦住明显不是集数的数字，而正则自己
# 写的就是三位数。
_MAX_ENUMERATED_EPISODES = 999
_RESOURCE_FULL_SEASON_RE = re.compile(r"(?:全|完结)\s*(\d{1,3})\s*[集话]", re.I)
_RESOURCE_EXPLICIT_FULL_SEASON_RE = re.compile(
    r"(?:(?:\bs\s*0*(\d{1,2})\b)|(?:第\s*(\d{1,2})\s*季))"
    r".{0,16}?(?:全|完结)\s*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_RESOURCE_MOVIE_RE = re.compile(r"(?:电影|\bmovie\b|\bfilm\b)", re.I)
_RESOURCE_TITLE_STOP_RE = re.compile(
    r"(?:🍿|⭐|🌟|✨|🔶|🟣|🎭|📽|🌍|🗣|👥|📖|💾|🔗|🙋|"
    r"(?:评分|类型|题材|地区|语言|主演|简介|大小|链接|投稿人)\s*[:：])",
    re.I,
)
_RESOURCE_TITLE_BOUNDARY_RE = re.compile(
    r"(?:https?://|(?:www\.)?115(?:cdn)?\.com/s/|"
    r"\b(?:2160p|1080p|720p|4k|x265|x264|hevc|avc|h\.?26[45]|hdr10|hdr|sdr|"
    r"dv|vivid|webrip|web-dl|bluray|remux|atmos|aac|ddp|dts|truehd)\b|"
    r"(?:高码率|杜比(?:视界|全景声|环绕声)?|60\s*帧|120\s*帧)|"
    r"[✨🔶🟣🍿⭐🌟🎭📽🌍🗣👥📖💾🔗🙋])",
    re.I,
)
_RESOURCE_NOISE_RE = re.compile(
    r"(?:\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）|"
    r"\bs\s*0*\d{1,2}\s*[-~至到]\s*s?\s*0*\d{1,2}\b|"
    r"\bs\s*0*\d{1,2}\s*e\s*0*\d{1,3}(?:\s*[-~至到]\s*(?:e\s*)?0*\d{1,3})?|"
    r"第\s*\d{1,2}\s*季|第\s*\d{1,3}(?:\s*[-~至到]\s*\d{1,3})?\s*[集话]|"
    r"(?:更|更新至|更新到|已更至|已更新至)\s*(?:第\s*)?\d{1,3}\s*[集话]|"
    r"(?:全|完结)\s*\d{1,3}\s*[集话]|(?:全集|全季|整季)|\b(?:19|20)\d{2}\b|"
    r"\b(?:2160p|1080p|720p|4k|x265|x264|hevc|avc|h\.?26[45]|hdr10|hdr|sdr|dv|"
    r"webrip|web-dl|bluray|remux|atmos|aac|ddp|dts|truehd)\b)",
    re.I,
)


# 一条标题里并排放两部作品时，中间总有一个分隔符。逗号也算——中文标题里它确实
# 是正文（《你好，之华》），但拦它的是下面那道两段闸，不是这里：「你好」这一段
# 数不出集号，切了也不算多作品，整串照旧当一部解析。真正需要它的是
# ``凡人修仙传 EP150，诡秘之主S01E03，云深不知梦S01E01-02`` 这种——不切逗号，
# 三部剧的集号会一起记在凡人修仙传名下，而它自己的 EP150 反倒丢了。
# 全角 ``，``(U+FF0C) 在 ``parse_resource_structure`` 开头的 NFKC 里已经变成半角，
# 这里只写半角就够。
_RESOURCE_WORK_SPLIT_RE = re.compile(r"[+&|丨、,]")
# ``遮天119``：作品名后面直接跟集号，中间什么都不写。这种写法只在分段之后才敢
# 认——中文字紧挨着数字，把 ``HDR10``、``x265``、``2.6G`` 这些技术标记挡在外面
# （它们的数字前面是拉丁字母），而整串标题上「名字后面的数字」还可能是季号或者
# 年番编号，猜错就把集号写进资源库了。
_RESOURCE_TRAILING_EPISODE_RE = re.compile(r"(?<=[\u3400-\u9fff])\s?0*(\d{1,3})$")


def _work_segments(raw: str) -> List[str]:
    """标题第一行按分隔符切成段。

    只切第一行：网盘帖的正文里 ``、`` 是顿号（「仙、妖、魔三族」）、``&`` 出现在
    ``Sci-Fi & Fantasy`` 这类 TMDB 类型名里，而并排的两部作品一定写在开头那行。
    链接内部的分隔符也不切——ed2k 的 ``|`` 是它自己的字段边界。
    """

    head = raw.split("\n", 1)[0]
    url_spans = [match.span() for match in _RESOURCE_URL_RE.finditer(head)]
    parts: List[str] = []
    start = 0
    for match in _RESOURCE_WORK_SPLIT_RE.finditer(head):
        if any(begin <= match.start() < end for begin, end in url_spans):
            continue
        parts.append(head[start:match.start()])
        start = match.end()
    parts.append(head[start:])
    return [part.strip() for part in parts if part.strip()]


def parse_resource_structure(value: str, *, identity_claims: bool = False) -> ResourceStructure:
    """Extract season/episode coverage without guessing a media identity.

    A declared ``全 N 集`` pack retains both its ``season_pack`` marker and the
    explicit 1..N coverage bound, so it can be shared safely without claiming
    later specials or episodes that were not present in the title.

    一条标题里并排装着两部作品时，按段分别解析，每段只带自己的季集——判定刻意
    保守：至少两段各自解析出「叫得出名字 + 数得出集号」才算多作品，否则整串仍
    按一部作品处理，单作品资源的解析结果一个字节都不变。
    """

    segments = _work_segments(unicodedata.normalize("NFKC", value or "").strip())
    if len(segments) < 2:
        whole = _parse_one_work(value, identity_claims=identity_claims)
        return replace(
            whole,
            works=whole.works if identity_claims else (ResourceWorkCoverage(
                whole.title, whole.coverage_groups, whole.season_guessed, whole.episodes if whole.season is None else (),
            ),),
        )
    parsed = [_read_work_segment(segment, identity_claims=identity_claims) for segment in segments]
    named = [
        structure for structure in parsed
        if normalize_title(structure.title)
        and bool(structure.episodes)
    ]
    if len(named) < 2:
        whole = _parse_one_work(value, identity_claims=identity_claims)
        return replace(
            whole,
            works=whole.works if identity_claims else (ResourceWorkCoverage(
                whole.title, whole.coverage_groups, whole.season_guessed, whole.episodes if whole.season is None else (),
            ),),
        )
    # 顶层各列描述的是「第一部作品」——第一段若连集号都没有（``4K+沧元图S02E63
    # +灵笼S02E09``），就退到第一段说得出集号的，免得整条资源的覆盖凭空消失。
    head = named[0]
    return replace(
        head,
        works=tuple(
            structure.works[0] if identity_claims else ResourceWorkCoverage(
                structure.title, structure.coverage_groups, structure.season_guessed,
                structure.episodes if structure.season is None else (),
            )
            for structure in parsed
        ),
        # 顶层这一列的意思是「这条标题里有没有凭空造出来的季号」，所以按段取或：
        # 一条 ``灵笼S02E09+沧元图更65集`` 里后半段的季号照样是猜的，闸门要看得见。
        season_guessed=any(structure.season_guessed for structure in parsed),
    )


def _read_work_segment(segment: str, *, identity_claims: bool = False) -> ResourceStructure:
    """多作品标题里的一段。集号一个都没读出来时，再看看名字后面那串数字。"""

    structure = _parse_one_work(segment, identity_claims=identity_claims)
    if any(group.episodes for group in structure.coverage_groups):
        return structure
    trailing = _RESOURCE_TRAILING_EPISODE_RE.search(segment)
    if not trailing:
        return structure
    # 写成中文集号而不是 ``E119``：季号没人写出来，而「第 N 集」这种写法在
    # ``_parse_one_work`` 里本来就兜底到第 1 季，和 ``更 N 集`` 是同一条规矩。
    return _parse_one_work(
        _RESOURCE_TRAILING_EPISODE_RE.sub(f" 第{trailing.group(1)}集", segment), identity_claims=identity_claims
    )


def _parse_one_work(value: str, *, identity_claims: bool = False) -> ResourceStructure:
    """一部作品的解析。整串标题、或多作品标题里的一段，走的都是这里。"""

    raw = claim_text(value).strip()
    season_match = _RESOURCE_SEASON_RE.search(raw)
    default_season = (
        int(next((part for part in season_match.groups() if part), "0"))
        if season_match else None
    )
    if default_season is None:
        explicit_episode_season = re.search(
            r"\bs\s*0*(\d{1,2})\s*e", raw, re.I
        )
        if explicit_episode_season:
            default_season = int(explicit_episode_season.group(1))
    # 「第二季」和「第 2 季」是同一句话，只是网盘帖里前者更常见。之前只认阿拉伯
    # 数字，於是「百年孤独 第二季 更07集」的季号整个落空，被下面的兜底当成第一
    # 季——第二季的更新就这样记到了第一季的覆盖里。
    if default_season is None:
        chinese_season = _RESOURCE_CHINESE_SEASON_RE.search(raw)
        if chinese_season:
            default_season = _chinese_number(chinese_season.group(1))
    # 到这里为止读到的季号，才是标题**真写出来**的那个。下面两条兜底会凭空造一个
    # 第 1 季出来，造完就和真写的混在同一个变量里，事后再也分不出。所以在造之前
    # 先记下来：往下凡是拿 ``default_season`` 当季号的落点，季号都是猜的。
    #
    # 只看这一个标志不够。``\b`` 在 CJK 紧邻拉丁字母处不成立，``沧元图S02E63`` 的
    # 季号在上面三条里一条都读不出来，却由 ``_RESOURCE_EPISODE_RE`` 自带的显式季号
    # 补上了——那是真写出来的，不能算猜。所以逐个落点记：自带显式季号的不记，
    # 拿兜底值的才记。
    declared_season = default_season is not None
    unknown_season = -1 if identity_claims else 0
    fallback_season = default_season if default_season is not None else unknown_season
    guessed_seasons: set[int] = set()
    up_to_matches = list(_RESOURCE_UP_TO_EPISODE_RE.finditer(raw))
    # Chinese resource posts commonly use “更182集” / “更新至第182集”
    # without an explicit season.  Treat that as the first season's cumulative
    # coverage; “年番4” is an arc label, not a TMDB season marker.
    # 「第 19 话」和「更 182 集」是同一类中文写法，季号一样从不写出来。后者
    # 早就兜底到第一季了，前者却连集号一起丢掉——单集帖因此在覆盖表里是空的，
    # 而没有季号的资源在 classify 那一步会被整条跳过。
    grouped: dict[int, set[int]] = {}
    group_kinds: dict[int, str] = {}
    url_spans = [match.span() for match in _RESOURCE_URL_RE.finditer(raw)]

    def overlaps_url(span: tuple[int, int]) -> bool:
        return any(span[0] < end and start < span[1] for start, end in url_spans)

    for match in _RESOURCE_SEASON_RANGE_RE.finditer(raw):
        if overlaps_url(match.span()):
            continue
        start, end = int(match.group(1)), int(match.group(2))
        if abs(end - start) > 20:
            continue
        for season_number in range(min(start, end), max(start, end) + 1):
            grouped.setdefault(season_number, set())
            group_kinds[season_number] = "season_pack"

    episode_range_spans: list[tuple[int, int]] = []
    for match in _RESOURCE_EPISODE_RANGE_RE.finditer(raw):
        if overlaps_url(match.span()):
            continue
        episode_range_spans.append(match.span())
        resolved_season = int(match.group(1)) if match.group(1) else fallback_season
        if not match.group(1) and not declared_season:
            guessed_seasons.add(resolved_season)
        start, end = int(match.group(2)), int(match.group(3))
        if abs(end - start) <= 200:
            grouped.setdefault(resolved_season, set()).update(
                range(min(start, end), max(start, end) + 1)
            )
            group_kinds.setdefault(resolved_season, "episodes")

    for match in _RESOURCE_CHINESE_EPISODE_RANGE_RE.finditer(raw):
        episode_range_spans.append(match.span())
        resolved_season = fallback_season
        if not declared_season:
            guessed_seasons.add(resolved_season)
        start, end = int(match.group(1)), int(match.group(2))
        if abs(end - start) <= 200:
            grouped.setdefault(resolved_season, set()).update(
                range(min(start, end), max(start, end) + 1)
            )
            group_kinds.setdefault(resolved_season, "episodes")

    for match in up_to_matches:
        episode_range_spans.append(match.span())
        resolved_season = fallback_season
        if not declared_season:
            guessed_seasons.add(resolved_season)
        end = int(match.group(1))
        if end <= _MAX_ENUMERATED_EPISODES:
            grouped.setdefault(resolved_season, set()).update(range(1, end + 1))
            group_kinds.setdefault(resolved_season, "episodes")

    for match in _RESOURCE_EPISODE_RE.finditer(raw):
        if overlaps_url(match.span()):
            continue
        if any(start <= match.start() and match.end() <= end for start, end in episode_range_spans):
            continue
        explicit_season, english_episode, chinese_episode = match.groups()
        resolved_season = int(explicit_season) if explicit_season else fallback_season
        number = english_episode or chinese_episode
        if number:
            if not explicit_season and not declared_season:
                guessed_seasons.add(resolved_season)
            grouped.setdefault(resolved_season, set()).add(int(number))
            group_kinds.setdefault(resolved_season, "episodes")

    if identity_claims or not any(grouped.values()):
        for match in _RESOURCE_ANIME_EPISODE_RE.finditer(raw):
            if overlaps_url(match.span()):
                continue
            if any(start <= match.start() and match.end() <= end for start,end in episode_range_spans):
                continue
            number = int(match.group(1) or match.group(2))
            if not number or number in _RESOURCE_ANIME_EPISODE_FALSE_FRIENDS:
                continue
            resolved_season = fallback_season
            if not declared_season:
                guessed_seasons.add(resolved_season)
            grouped.setdefault(resolved_season, set()).add(number)
            group_kinds.setdefault(resolved_season, "episodes")

    if not any(grouped.values()):
        bracket_season = fallback_season
        for match in _RESOURCE_BRACKET_EPISODE_RANGE_RE.finditer(raw):
            if overlaps_url(match.span()):
                continue
            start, end = int(match.group(1)), int(match.group(2))
            if not end or end < start or end - start > 200:
                continue
            if not declared_season:
                guessed_seasons.add(bracket_season)
            grouped.setdefault(bracket_season, set()).update(range(start, end + 1))
            group_kinds.setdefault(bracket_season, "episodes")
        if not any(grouped.values()):
            for match in _RESOURCE_BRACKET_EPISODE_RE.finditer(raw):
                if overlaps_url(match.span()):
                    continue
                number = int(match.group(1))
                if not number or number in _RESOURCE_ANIME_EPISODE_FALSE_FRIENDS:
                    continue
                if not declared_season:
                    guessed_seasons.add(bracket_season)
                grouped.setdefault(bracket_season, set()).add(number)
                group_kinds.setdefault(bracket_season, "episodes")

    for match in _RESOURCE_EXPLICIT_FULL_SEASON_RE.finditer(raw):
        resolved_season = int(match.group(1) or match.group(2))
        count = int(match.group(3))
        if count <= _MAX_ENUMERATED_EPISODES:
            grouped.setdefault(resolved_season, set()).update(range(1, count + 1))
            group_kinds[resolved_season] = "season_pack"

    full = _RESOURCE_FULL_SEASON_RE.search(raw)
    if full and fallback_season not in grouped:
        resolved_season = fallback_season
        count = int(full.group(1))
        if count <= _MAX_ENUMERATED_EPISODES and not declared_season:
            guessed_seasons.add(resolved_season)
        if count <= _MAX_ENUMERATED_EPISODES:
            grouped[resolved_season] = set(range(1, count + 1))
            group_kinds[resolved_season] = "season_pack"

    for match in _RESOURCE_SEASON_RE.finditer(raw):
        resolved_season = int(next(part for part in match.groups() if part))
        grouped.setdefault(resolved_season, set())
        group_kinds.setdefault(resolved_season, "season")

    coverage_groups = tuple(
        ResourceCoverageGroup(
            season=value,
            episodes=tuple(sorted(episode for episode in grouped[value] if episode > 0)),
            coverage_kind=group_kinds.get(value, "episodes" if grouped[value] else "season"),
        )
        for value in sorted(grouped) if value >= (0 if identity_claims else 1)
    )
    # 有任何一段的季号是造出来的，这一份就算「季号存疑」。没解析出覆盖的不算：
    # 那不是「猜错了季号」，是「压根没读出季集」，两回事。
    season_guessed = bool(guessed_seasons) and bool(grouped)
    season = coverage_groups[0].season if coverage_groups else None
    unseasoned = tuple(sorted(grouped.get(unknown_season, set()) | ({int(m.group(1)) for m in _RESOURCE_UNSEASONED_EPISODE_RE.finditer(raw)
                              if int(m.group(1)) > 0} if not coverage_groups else set()))) if identity_claims or not coverage_groups else ()
    season_guessed = season_guessed or bool(unseasoned)
    episodes = coverage_groups[0].episodes if coverage_groups else unseasoned
    coverage_kind = (
        coverage_groups[0].coverage_kind
        if len(coverage_groups) == 1
        else ("season_pack" if coverage_groups and all(
            group.coverage_kind == "season_pack" for group in coverage_groups
        ) else "episodes")
    )
    year_matches = list(_RESOURCE_YEAR_RE.finditer(raw))
    year_match = year_matches[-1] if year_matches else None
    year = int(year_match.group(1)) if year_match else None
    kind = "tv" if coverage_groups or full or unseasoned else ("movie" if _RESOURCE_MOVIE_RE.search(raw) else None)
    # Preserve a bare numeric suffix as an unqualified claim. TV identity is
    # resolved at selection, so ingestion does not query subscriptions per row
    # or permanently lose claims collected before a subscription exists.
    if not episodes and kind is None and (claim := number_claim(raw)):
        episodes = (claim[1],)
        season_guessed = True
    title_source = re.sub(
        r"^(?:📺|🎬|📽️?)?\s*(?:(?:电视剧|剧集|电影|动漫|综艺)\s*[:：]\s*|(?:名称|标题)\s*[:：]\s*)",
        "",
        raw,
    )
    boundary_starts: list[int] = []
    for pattern in (
        _RESOURCE_YEAR_RE,
        _RESOURCE_SEASON_RANGE_RE,
        _RESOURCE_EPISODE_RANGE_RE,
        _RESOURCE_UP_TO_EPISODE_RE,
        _RESOURCE_SEASON_RE,
        _RESOURCE_EPISODE_RE,
        _RESOURCE_ANIME_EPISODE_RE,
        _RESOURCE_FULL_SEASON_RE,
        _RESOURCE_UNSEASONED_EPISODE_RE,
        _RESOURCE_TITLE_STOP_RE,
        _RESOURCE_TITLE_BOUNDARY_RE,
    ):
        boundary_match = pattern.search(title_source)
        if boundary_match and boundary_match.start() > 0:
            boundary_starts.append(boundary_match.start())
    if boundary_starts:
        title_source = title_source[:min(boundary_starts)]
    title = _RESOURCE_NOISE_RE.sub(" ", title_source)
    title = "".join(
        character
        for character in title
        if unicodedata.category(character) != "So"
        and character not in {"\ufe0f", "\u200b", "\u200c", "\u200d", "\ufeff"}
    )
    title = re.sub(
        r"(?<=[\u3400-\u9fff\uac00-\ud7af]),(?=[\u3400-\u9fff\uac00-\ud7af])",
        "，",
        title,
    )
    title = re.sub(r"^[^0-9A-Za-z\u3400-\u9fff\uac00-\ud7af]+", "", title)
    title = re.sub(r"\s+", " ", title).strip(" ._-—([{（【") or raw
    confidence = 30
    if title and normalize_title(title):
        confidence += 20
    if kind:
        confidence += 20
    if season:
        confidence += 10
    if episodes or coverage_kind == "season_pack":
        confidence += 20
    return ResourceStructure(
        title=title[:512], kind=kind, year=year, season=season,
        episodes=episodes,
        coverage_kind=coverage_kind, confidence=min(confidence, 100),
        coverage_groups=coverage_groups, season_guessed=season_guessed,
        works=(ResourceWorkCoverage(title[:512],coverage_groups,season_guessed,
               unseasoned or (episodes if season is None else ())),) if identity_claims else (),
    )


def origin_works_json(structure: ResourceStructure) -> Optional[str]:
    """多作品资源的分段结果，写进 ``resource_origin.structured_works_json``。
    """

    if len(structure.works) < 2:
        return None
    return json.dumps(
        [
            {
                "title": work.title,
                "unseasonedEpisodes": list(work.unseasoned_episodes),
                "coverage": [
                    {
                        "season": int(group.season),
                        "episodes": [int(value) for value in group.episodes],
                        "coverageKind": (
                            "season_pack" if group.coverage_kind == "season_pack"
                            else ("episode" if group.episodes else "season")
                        ),
                    }
                    for group in work.coverage_groups
                ],
            }
            for work in structure.works
        ],
        ensure_ascii=False,
    )


def number_claim(value: str) -> tuple[str, int] | None:
    """A bare suffix is only a claim; the catalog must first know the TV title."""
    head = claim_text(value).split("\n", 1)[0]
    head = _RESOURCE_TITLE_BOUNDARY_RE.split(head, maxsplit=1)[0].strip(" ._-")
    match = re.fullmatch(r"(.+?[\u3400-\u9fff])\s*(\d{1,3})(?:\s*[集话])?", head)
    if not match or not 0 < int(match.group(2)) < 1000:
        return None
    return match.group(1).strip(), int(match.group(2))


def origin_works(value: Optional[str]) -> List[Dict[str, Any]]:
    """读回分段结果。写坏了就当没有，退回单作品那条路，不要让分类整个停下来。"""

    try:
        parsed = json.loads(value or "null")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list) or len(parsed) < 2:
        return []
    works: List[Dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            return []
        groups = entry.get("coverage")
        works.append({
            "title": str(entry.get("title") or ""),
            "unseasonedEpisodes": [int(n) for n in entry.get("unseasonedEpisodes", []) if 0 < int(n) < 1000],
            "coverage": [
                {
                    "season": int(group.get("season") or 0),
                    "episodes": [int(number) for number in group.get("episodes") or []],
                    "coverageKind": str(group.get("coverageKind") or "episode"),
                }
                for group in (groups if isinstance(groups, list) else [])
                if isinstance(group, dict) and int(group.get("season") or 0) > 0
            ],
        })
    return works


def observed_coverage_json(groups: Dict[int, Sequence[int]]) -> str:
    """转存回来的文件写着的季集，存进 ``resource_origin.observed_coverage_json``。

    单独存一列，而不是就地改 ``structured_season``：解析每次重新入库都重跑，
    观测一份分享只发生一次，挤在同一组列里抢，观测必然被碾掉。
    """

    return json.dumps(
        [
            {
                "season": int(season),
                "episodes": sorted({int(number) for number in episodes if int(number) > 0}),
            }
            for season, episodes in sorted(groups.items())
            if int(season) > 0
        ],
        ensure_ascii=False,
    )


def observed_coverage(value: Optional[str]) -> Dict[int, List[int]]:
    """读回观测结果。写坏了就当没观测过，退回解析那条路，别让入库整个停下来。"""

    try:
        parsed = json.loads(value or "null")
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, list):
        return {}
    groups: Dict[int, List[int]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            return {}
        try:
            season = int(entry.get("season") or 0)
            episodes = sorted({
                int(number) for number in entry.get("episodes") or []
                if int(number) > 0
            })
        except (TypeError, ValueError):
            return {}
        if season > 0:
            groups[season] = episodes
    return groups


def parse_download_link_structure(value: str, url: str) -> ResourceStructure:
    """Structure of the one file an offline-download link posted in *value* holds.

    An ed2k/magnet link is normally posted inside a caption that also
    advertises a whole-season 网盘 share, so caption-level markers such as
    ``【更184集】`` would claim 184 episodes for a single-episode file — and a
    resource claiming episode 1 is a resource that will be fetched for episode
    1.  The title still comes from the caption, which names the work far better
    than a release filename does, but the coverage does not:

    * the link's own filename wins whenever it states a season/episode span;
    * otherwise the caption stands, minus its cumulative ``更N集`` marker.
      That marker counts what the accompanying share has accumulated over
      time, which a single file is never; an explicit ``第1-6集`` or ``全N集``
      describes a bundle, which a single file may well be.

    A link left with no coverage is one whose episode nobody can name.  It
    stays in the catalog for a human to use, and is offered to no episode.
    """

    base = parse_resource_structure(value)
    name = download_link_filename(url)
    source = parse_resource_structure(name) if name else None
    if source is None or not (source.coverage_groups or source.episodes):
        source = parse_resource_structure(_RESOURCE_UP_TO_EPISODE_RE.sub(" ", value))
    return replace(
        base,
        season=source.season,
        episodes=source.episodes,
        coverage_kind=source.coverage_kind,
        coverage_groups=source.coverage_groups,
        season_guessed=source.season_guessed,
        # 一条离线链接就是一个文件，一个文件只属于一部作品——caption 里并排提到
        # 的另一部跟它没有关系。
        works=(ResourceWorkCoverage(base.title, source.coverage_groups, source.season_guessed,
                                   source.episodes if source.season is None else ()),),
    )


def progress_only_episode(value: str) -> int | None:
    """Return the advertised update number only for an unambiguous progress post."""
    text = claim_text(value)
    updates = {int(match.group(1)) for match in _RESOURCE_UP_TO_EPISODE_RE.finditer(text)}
    if len(updates) != 1:
        return None
    remaining = parse_resource_structure(_RESOURCE_UP_TO_EPISODE_RE.sub(" ", text), identity_claims=True)
    if any(work.coverage_groups or work.unseasoned_episodes for work in remaining.works):
        return None
    return updates.pop() or None

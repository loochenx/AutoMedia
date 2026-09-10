"""Choose single episodes out of a hand-pasted 115 pack.

The pipeline's own selection answers "which resource covers this episode".
This module answers a narrower question the search never asks: given one share
someone pasted and the episodes a subscription is still missing, which file
inside it is each missing episode, and which files are not usable at all.

Nothing here talks to 115 or to the database.  It takes the listing
``Pan115Client.walk_share`` returns and produces the table a person confirms,
so the rules that decide what gets received can be read -- and tested --
without a network or a share.
"""

import os
import re
import unicodedata
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.organizer import VIDEO_EXTENSIONS, _quality_tokens, _wins
from app.services.season_alias import untranslate


# ``S01E85``, and the ranges that name several episodes in one file.
_SEASON_EPISODE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])[Ss](\d{1,3})[Ee](\d{1,4})(?![0-9])"
)
_SEASON_EPISODE_SPAN_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])[Ss](\d{1,3})[Ee](\d{1,4})\s*[-~—–]\s*(?:[Ee])?(\d{1,4})(?![0-9])"
)
_CHINESE_EPISODE_RE = re.compile(r"第\s*0*(\d{1,4})\s*[集話话]")
_CHINESE_EPISODE_SPAN_RE = re.compile(
    r"第\s*0*(\d{1,4})\s*[-~—–至到]\s*0*(\d{1,4})\s*[集話话]"
)
_EP_RE = re.compile(r"(?:^|[^A-Za-z0-9])[Ee][Pp]\s*\.?\s*0*(\d{1,4})(?![0-9])")
_EP_SPAN_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])[Ee][Pp]\s*\.?\s*0*(\d{1,4})\s*[-~—–]\s*(?:[Ee][Pp]?)?0*(\d{1,4})(?![0-9])"
)
# 【4K】/(2023) and friends carry release attributes, not names.
_PUNCTUATION_RE = re.compile(r"[\s._\-–—~·:：/\\|,，、'\"“”‘’()（）\[\]【】{}]+")


# 触顶就如实说清楚——「没找到这一集」和「没读到这一集所在的目录」是两件事。
SHARE_WALK_NOTES = {
    "directory_limit": "分享里的目录太多，只读了前面一部分，结果可能不全",
    "time_limit": "读取分享超时，只读到了一部分，结果可能不全",
    "file_limit": "分享里的文件太多，只读了前面一部分，结果可能不全",
}


@lru_cache(maxsize=1)
def _simplifier() -> Any:
    """繁体折成简体的转换器。词典加载很贵，一个进程只建一次。

    装不上或建不起来就返回 ``None``，挑集照旧按原样比——认不出繁体是退步，
    因此打不开词典而整个挑不动是更大的退步。
    """

    try:
        from opencc import OpenCC
    except ImportError:  # pragma: no cover - 和 resource_catalog 同一个兜底
        return None
    try:
        return OpenCC("t2s")
    except Exception:  # pragma: no cover - 词典缺失不该拖垮挑集
        return None


@lru_cache(maxsize=8192)
def normalize(value: str) -> str:
    """Fold a name down to what two spellings of the same title share.

    分享里的文件名写繁体、订阅标题写简体是常事——``一念永恆 S03E59.mp4`` 对
    ``一念永恒``，差的就是一个字。两边都折成简体再比；纯简体折过之后还是自己。
    """

    folded = unicodedata.normalize("NFKC", str(value or "")).casefold()
    stripped = _PUNCTUATION_RE.sub("", folded)
    converter = _simplifier()
    if converter is None:
        return stripped
    try:
        return str(converter.convert(stripped))
    except Exception:  # pragma: no cover - 转换失败就按原样比
        return stripped


def names_work(value: str, titles: Sequence[str]) -> bool:
    """Whether ``value`` carries one of the work's titles."""
    haystack = normalize(value)
    if not haystack:
        return False
    return any(
        needle and needle in haystack
        for needle in (normalize(title) for title in titles)
    )


def episode_span(value: str) -> Optional[Tuple[Optional[int], int, int]]:
    """Read the (season, first, last) episodes a name claims.

    ``None`` for the season means the name gave an episode but never said
    which season it belongs to -- a distinction the caller has to keep, since
    assuming a season is exactly the guess this feature must not make on its
    own when a subscription spans more than one.
    """

    stem = os.path.splitext(str(value or ""))[0]
    text = unicodedata.normalize("NFKC", stem)

    span = _SEASON_EPISODE_SPAN_RE.search(text)
    if span:
        first, last = int(span.group(2)), int(span.group(3))
        return int(span.group(1)), min(first, last), max(first, last)
    single = _SEASON_EPISODE_RE.search(text)
    if single:
        episode = int(single.group(2))
        return int(single.group(1)), episode, episode

    for span_pattern, single_pattern in (
        (_CHINESE_EPISODE_SPAN_RE, _CHINESE_EPISODE_RE),
        (_EP_SPAN_RE, _EP_RE),
    ):
        span = span_pattern.search(text)
        if span:
            first, last = int(span.group(1)), int(span.group(2))
            return None, min(first, last), max(first, last)
        single = single_pattern.search(text)
        if single:
            episode = int(single.group(1))
            return None, episode, episode
    return None


def _is_video(name: str) -> bool:
    return os.path.splitext(name or "")[1].lower() in VIDEO_EXTENSIONS


def _display_path(parents: Sequence[str], name: str) -> str:
    return "/".join([*[str(part) for part in parents], name])


def build_preview(
    files: Sequence[Dict[str, Any]],
    wanted: Sequence[Dict[str, Any]],
    titles: Sequence[str],
    aliases: Optional[Dict[int, List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Match every missing episode against the share, and say what happened.

    ``wanted`` holds one entry per episode still waiting for a resource
    (``taskId``/``season``/``episode``); the result holds exactly one row per
    entry, in the same order, so an episode the pack does not carry is as
    visible as one it does.

    Four rules decide a row, and each of them is a decision someone made:

    * the work's name must appear in the file's own name, its folder or its
      parent folder, so a pack holding forty shows cannot cross-assign one;
    * 包里的文件名写的是发布组的季集，``wanted`` 写的是 TMDB 的，所以每一集
      都拿 ``aliases`` 翻一遍再比——只认已生效的对照，和转存前那道闸读的是
      同一份（见 ``PipelineEngine._alias_coordinates``）；
    * a file naming several episodes is offered to none of them -- the
      organizer never splits a video, so receiving it would strand the file;
    * when several files fit, the better release wins on the shared rule
      (画质优先，分不出按体积), read from the whole path because a pack keeps
      its quality on the folder (``【4K.60帧收藏版】``) as often as on the file.
    """

    seasons_wanted = {int(item["season"]) for item in wanted}
    single_season = len(seasons_wanted) == 1
    # 「第 49 集」这种不写季号的名字归到哪一季：只有一季要填、又没有对照时，
    # 季号只有一个可能，直接归给它，人不必再确认一遍。横跨几季、或者这部剧
    # 有已生效的对照时都不行——有对照时「第 49 集」既可能是 TMDB 的第 49
    # 集，也可能是发布组的第 49 集（TMDB 的第 155 集）。那就不归档，留成一个
    # 问题，下面按集号提给每一种可能。
    assumed_season = (
        next(iter(seasons_wanted)) if single_season and not aliases else None
    )

    # episode number -> the usable files that name it, and the merged ones
    # that cover it without being splittable.
    usable: Dict[Tuple[Optional[int], int], List[Dict[str, Any]]] = {}
    merged: Dict[int, List[Dict[str, Any]]] = {}
    for item in files:
        name = str(item.get("name") or "")
        if not _is_video(name):
            continue
        parents = [str(part) for part in (item.get("parents") or [])]
        if not names_work(name, titles) and not any(
            names_work(part, titles) for part in parents[-2:]
        ):
            continue
        span = episode_span(name)
        if span is None:
            continue
        season, first, last = span
        entry = {
            "fileId": str(item.get("fileId") or ""),
            "name": name,
            "size": int(item.get("size") or 0),
            "path": _display_path(parents, name),
            "seasonAssumed": season is None and assumed_season is None,
        }
        if not entry["fileId"]:
            continue
        if last > first:
            for episode in range(first, last + 1):
                merged.setdefault(episode, []).append(entry)
            continue
        key = (season if season is not None else assumed_season, first)
        usable.setdefault(key, []).append(entry)

    rows: List[Dict[str, Any]] = []
    for item in wanted:
        season, episode = int(item["season"]), int(item["episode"])
        # 同一集在两套编号下是两个名字。``一念永恒 S03E49.mp4`` 就是 TMDB 的
        # S01E155，不翻译的话这里只会说「这个包里没有这一集」——而这部剧的
        # 资源全是按发布组季号命名的，等于整条补集的路对它永远是空的。
        coordinates = list(dict.fromkeys(
            [(season, episode), *untranslate(aliases or {}, season, episode)]
        ))
        options: List[Dict[str, Any]] = []
        for coordinate in coordinates:
            options.extend(usable.get(coordinate, ()))
        if assumed_season is None:
            # Only a name that never said which season it belongs to can be
            # offered to an episode number in another season, and it is
            # offered as a question rather than as an answer.  有对照时同一个
            # 集号有两种读法，两种都提，都提成问题。
            for _, number in coordinates:
                options.extend(usable.get((None, number), ()))
        options.sort(
            key=lambda entry: (entry["seasonAssumed"], -entry["size"], entry["name"])
        )
        best: Optional[Dict[str, Any]] = None
        for entry in options:
            if best is None or _wins(
                "quality", (entry["path"], entry["size"]), (best["path"], best["size"])
            ):
                best = entry
        row: Dict[str, Any] = {
            "taskId": item["taskId"],
            "season": season,
            "episode": episode,
            "title": item.get("title"),
            "options": options,
            "fileId": best["fileId"] if best else None,
            "fileName": best["name"] if best else None,
            "path": best["path"] if best else None,
            "size": best["size"] if best else 0,
            "quality": _quality_tokens(best["path"]) if best else [],
            "selected": False,
            "status": "missing",
            "note": None,
        }
        covering = next(
            (
                merged[number] for _, number in coordinates
                if merged.get(number)
            ),
            None,
        )
        if best is None and covering:
            example = covering[0]
            row.update({
                "status": "merged",
                "path": example["path"],
                "size": example["size"],
                "note": f"多集合并文件（{example['name']}），无法拆分",
            })
        elif best is None:
            row["note"] = "这个包里没有这一集"
        elif best["seasonAssumed"]:
            row.update({
                "status": "season_unknown",
                "note": "文件名没写季号，请确认是否属于这一季",
            })
        else:
            row.update({"status": "matched", "selected": True})
            if len(options) > 1:
                row["note"] = f"{len(options)} 个版本，已选清晰度更高的"
        rows.append(row)
    return rows


def coverage_from_names(
    names: Sequence[str], titles: Sequence[str]
) -> Tuple[Optional[Dict[str, Any]], str]:
    """从分享里的文件名读出这个包自称是发布组的第几季、哪几集。

    标题只写「一念永恒（第9集）」的资源，解析层填不出季号，只好当成第 1 季
    ——实测三次全错，每次都换回一个转错的包和一个没人认领的文件。而包里的
    文件名往往写着 ``S03E09``，转存**前**就看得见：``share/snap`` 读回来的
    行既带 id 也带名字，转存那条路只取了 id。这个函数读的就是被扔掉的那半。

    返回 ``(覆盖, 一句为什么)``。覆盖是 ``None`` 表示读不出来——名字里没有
    季号，或者几个名字各说各的。读不出来不是失败，是「不知道」：调用方该停下
    来问人，而不是接着猜。``episode_span`` 在名字没写季号时返回 ``None``，
    这里原样保留它那个「不知道」，一个字都不补。
    """

    seasons: Dict[int, List[int]] = {}
    unnumbered = 0
    other_work = 0
    for value in names:
        name = str(value or "")
        if not _is_video(name):
            continue
        if titles and not names_work(name, titles):
            # 一个分享装两部剧是常事，别人的季号不能替这部剧作证。数一笔：
            # 「包里的视频都不是这部剧」和「名字里读不出季集」是两回事，
            # 停下来问人的时候，人要看的正是这个区别。
            other_work += 1
            continue
        span = episode_span(name)
        if span is None:
            continue
        season, first, last = span
        if season is None:
            # 名字给了集号却没给季号。这正是标题解析当初编出第 1 季的地方，
            # 这里不重蹈覆辙：数一笔，然后照样当作不知道。
            unnumbered += 1
            continue
        seasons.setdefault(season, []).extend(range(first, last + 1))
    if not seasons:
        if unnumbered:
            return None, f"包里 {unnumbered} 个文件写了集号但没写季号"
        if other_work:
            return None, f"包里 {other_work} 个视频文件，名字都不是这部剧"
        return None, "包里没有认得出季集的视频文件"
    if len(seasons) > 1:
        listed = "、".join(f"第 {season} 季" for season in sorted(seasons))
        return None, f"包里的文件名各说各的（{listed}）"
    season, episodes = next(iter(seasons.items()))
    return (
        {"season": season, "episodes": sorted(set(episodes))},
        f"包里的文件名写着第 {season} 季",
    )

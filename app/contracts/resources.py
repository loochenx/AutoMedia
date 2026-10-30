"""Provider-neutral resource structures, link boundaries and text primitives."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional, Tuple
from urllib.parse import SplitResult, parse_qsl, unquote, unquote_plus, urlsplit

def safe_urlsplit(value: Any) -> SplitResult:
    """``urlsplit`` 不会抛异常的那一版。

    我们喂给它的「URL」几乎全是从别人的帖子里正则抠出来的，本来就不保证合法。
    而 ``urlsplit`` 见到 netloc 里有方括号就当 IPv6 地址校验，不合格直接抛
    ``ValueError``——偏偏中文资源圈的 ed2k 链接几乎都长成
    ``ed2k://|file|[某某字幕组]片名.mkv|...|/``，字幕组名就写在方括号里，而
    ``//`` 后面到第一个 ``/`` 之间的东西全被当成 netloc。

    2026-09-06 为这件事付出的代价：LEO 频道的增量同步撞上这样一条消息，异常
    一路冒到 ``_sync_channel`` 外面，整个频道的索引被钉在同一条消息上二十小时，
    重试六次全败。解析不出来的链接就是解析不出来，返回空的各段，调用方现有的
    「这不是我要的链接」分支自然会接住它。
    """

    try:
        return urlsplit(str(value or ""))
    except ValueError:
        return SplitResult("", "", "", "", "")


_URL_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")


def url_scheme(value: Any) -> str:
    """链接的协议名。

    协议写在第一个冒号之前，读它不需要整条 URL 合法——而 ed2k 链接偏偏经常不
    合法（见 :func:`safe_urlsplit`）。走 ``safe_urlsplit`` 的话，一条
    ``ed2k://|file|[字幕组]…`` 会因为解析失败被当成 115 分享去转存，那是比
    抛异常更糟的结局。
    """

    match = _URL_SCHEME_RE.match(str(value or "").strip())
    return match.group(1).lower() if match else ""


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").lower()
    return re.sub(r"[^\w\u3400-\u9fff]+", "", normalized)


def download_link_filename(value: str) -> Optional[str]:
    """Return the single file an ed2k/magnet link names, when it names one.

    An offline-download link addresses exactly one file and carries its name in
    the URI itself.  That name is the only trustworthy statement of what the
    link delivers; the caption around it usually advertises a whole-season
    share instead.
    """

    raw = str(value or "").strip()
    scheme = url_scheme(raw)
    if scheme == "ed2k":
        # ed2k://|file|<name>|<size>|<hash>|/ -- the name is the third field
        # and may itself contain spaces, apostrophes and dots.
        parts = raw.split("|")
        if len(parts) >= 5 and parts[1].lower() == "file":
            return unquote(parts[2]).strip() or None
        return None
    if scheme == "magnet":
        for key, item in parse_qsl(safe_urlsplit(raw).query, keep_blank_values=True):
            if key.lower() == "dn" and item.strip():
                return unquote_plus(item).strip()
    return None


@dataclass(frozen=True)
class ResourceCoverageGroup:
    season: int
    episodes: Tuple[int, ...]
    coverage_kind: str


@dataclass(frozen=True)
class ResourceWorkCoverage:
    """标题里的一段：这一段自己的作品名，和这一段自己的季集覆盖。

    一个分享装两部剧是常事——``沧元图S02E63+灵笼S02E09``。整串标题一起解析
    时，作品名只取最前面那一段，集号却把整串的正则命中合并成一份，于是灵笼的
    第 9 集被算进了沧元图的覆盖里。两个口径必须一致：谁的名字，就只带谁的集号。
    """

    title: str
    coverage_groups: Tuple[ResourceCoverageGroup, ...]
    # 这一段自己的季号是不是系统填出来的。顶层那一列按段取或，回答的是「整条
    # 标题里有没有可疑的季号」；转存前要决定花不花这几个 GB 时问的是另一件事:
    # 「我要转的这一段可不可信」——``一念永恒S03E59+遮天119`` 里遮天没写季号，
    # 一念永恒那段却写着 S03，两段不该共担一个答案。
    season_guessed: bool = False
    unseasoned_episodes: Tuple[int, ...] = ()


@dataclass(frozen=True)
class ResourceStructure:
    """Conservative structural facts extracted from a collected share title.

    These are deliberately *not* a TMDB identity.  A share title is often
    incomplete or misleading, so the parser keeps only observable facts and
    leaves canonical media association to the catalog binding layer.
    """

    title: str
    kind: Optional[str]
    year: Optional[int]
    season: Optional[int]
    episodes: Tuple[int, ...]
    coverage_kind: str
    confidence: int
    coverage_groups: Tuple[ResourceCoverageGroup, ...]
    # 分段结果。单作品资源只有一段（= 整串），分类时走的还是原来的路径；
    # 认定为多作品时每段一条，分类按段各归各家。
    works: Tuple[ResourceWorkCoverage, ...] = ()
    # 季号是标题里没写、由解析兜底造出来的吗。「更新至59集」和「第一季 更59集」
    # 解析完长得一模一样，事后分不出——可前者的第 1 季是凭空来的，发布组按自己
    # 的编号切包时它十有八九是错的。存下来，转存前那道闸靠它认人。
    season_guessed: bool = False


ED2K_LINK_PATTERN = (
    r"ed2k://\|file\|[^|\r\n<>]+\|\d+\|[0-9A-Fa-f]{32}\|"
    r"(?:[A-Za-z]=[^|\s<>]*\|)*/?"
)


MAGNET_LINK_PATTERN = r"magnet:\?[^\s<>'\"]+"

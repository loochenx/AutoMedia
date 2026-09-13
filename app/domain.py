import hashlib
import html
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import (
    SplitResult, parse_qsl, unquote, unquote_plus, urlencode, urlsplit,
    urlunsplit,
)


class TaskState(str, Enum):
    PENDING_SEARCH = "pending_search"
    SEARCHING = "searching"
    WAITING_RESOURCE = "waiting_resource"
    AWAITING_SELECTION = "awaiting_selection"
    PENDING_TRANSFER = "pending_transfer"
    TRANSFERRING = "transferring"
    PENDING_ORGANIZE = "pending_organize"
    ORGANIZING = "organizing"
    PENDING_STRM = "pending_strm"
    GENERATING_STRM = "generating_strm"
    PENDING_EMBY = "pending_emby"
    AWAITING_EMBY = "awaiting_emby"
    COMPLETED = "completed"
    ADOPTED = "adopted"
    FAILED = "failed"
    CANCELLED = "cancelled"


STATE_LABELS = {
    TaskState.PENDING_SEARCH: "待搜索",
    TaskState.SEARCHING: "搜索中",
    TaskState.WAITING_RESOURCE: "等待资源入库",
    TaskState.AWAITING_SELECTION: "待选源",
    TaskState.PENDING_TRANSFER: "待转存",
    TaskState.TRANSFERRING: "转存中",
    TaskState.PENDING_ORGANIZE: "待整理",
    TaskState.ORGANIZING: "整理中",
    TaskState.PENDING_STRM: "待生成 STRM",
    TaskState.GENERATING_STRM: "生成中",
    TaskState.PENDING_EMBY: "待 Emby 入库",
    TaskState.AWAITING_EMBY: "入库确认中",
    TaskState.COMPLETED: "已入库",
    # 收编和自己跑完，看的人只关心一件事：这一集在不在库里。在，就都叫「已入
    # 库」。是谁把它放进去的，任务时间线上写着，不必占着一个状态名去说。
    TaskState.ADOPTED: "已入库",
    TaskState.FAILED: "失败",
    TaskState.CANCELLED: "已取消",
}


_115_SHARE_HOSTS = {
    "115.com", "www.115.com", "115.cn", "www.115.cn",
    "115cdn.com", "www.115cdn.com", "115cdn.cn", "www.115cdn.cn",
    "115p.com", "www.115p.com", "anxia.com", "www.anxia.com",
}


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


def _coerce_known_115_url(value: str) -> str:
    raw = (value or "").strip()
    if raw.startswith("//"):
        candidate = "https:" + raw
    elif re.match(r"(?i)^(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115cdn\.cn|115p\.com|anxia\.com)(?:/|$)", raw):
        candidate = "https://" + raw
    else:
        return raw
    host = (safe_urlsplit(candidate).hostname or "").lower()
    return candidate if host in _115_SHARE_HOSTS else raw


# A task is settled once it stops competing for its episode: the episode is in
# the library however it got there, or the task was called off.  ``failed`` is
# deliberately not settled -- a failure is still something to act on, and its
# episode is still owed.
SETTLED_STATES = frozenset(
    {TaskState.COMPLETED, TaskState.ADOPTED, TaskState.CANCELLED}
)
SETTLED_STATE_VALUES = tuple(sorted(state.value for state in SETTLED_STATES))
# Inlined into the partial index and the queries that must agree with it.
# Built from the enum so a fourth settled state cannot be added in one place
# and forgotten in the others.
SETTLED_STATE_SQL = "(" + ", ".join(f"'{value}'" for value in SETTLED_STATE_VALUES) + ")"


ACTIVE_STATES = tuple(
    state.value for state in TaskState if state not in SETTLED_STATES
)


# 「还在跑」比「没落地」少一种：failed 不算 settled，因为重试能把它推回队列，
# 可一个失败的任务此刻并没有在跑。数活跃任务的地方问的是后者，所以要把 failed
# 和三个终态一起排除——同样从枚举里长出来，别再各写各的字面量。
FINISHED_STATE_VALUES = tuple(
    sorted(SETTLED_STATE_VALUES + (TaskState.FAILED.value,))
)
FINISHED_STATE_SQL = "(" + ", ".join(
    f"'{value}'" for value in FINISHED_STATE_VALUES
) + ")"


# TMDB 的 status 原文照存，映射只在这里做一次。Canceled 是 TMDB 的拼法，
# Cancelled 一并认下，免得哪天对面改拼写就把一整批剧读成还在追更。
SERIES_ENDED_STATUSES = frozenset({"ended", "canceled", "cancelled"})
# 媒体库列表在 SQL 里做同一个判断，从同一个集合长出来，别让两边各写一份。
SERIES_ENDED_SQL = "(" + ", ".join(
    f"'{value}'" for value in sorted(SERIES_ENDED_STATUSES)
) + ")"


def series_ended(status: Optional[str]) -> bool:
    """这部剧是不是已经播完了。取不到状态时按「还在追」算，宁可少断言。"""
    return status is not None and status.strip().lower() in SERIES_ENDED_STATUSES


# The enum above is declared in the order a task walks the pipeline, so its own
# positions are the forward order.  The three states that end a task -- or take
# it out of the pipeline entirely -- carry no position on purpose: arriving at
# one of them is news whatever came before it.
PIPELINE_PROGRESS: Dict[str, int] = {
    state.value: position
    for position, state in enumerate(TaskState)
    if state not in {TaskState.ADOPTED, TaskState.FAILED, TaskState.CANCELLED}
}


def _progress_of(event: Any, key: str) -> Optional[int]:
    """How far along the pipeline one end of a transition sits, if it sits on it."""
    try:
        value = event[key]
    except (KeyError, IndexError):
        return None
    return PIPELINE_PROGRESS.get(str(value or ""))


def advancing_events(events: Iterable[Any]) -> List[Any]:
    """The events where the task actually moved, dropping the idle spin.

    A task with nothing to download re-enters ``pending_search -> searching ->
    waiting_resource -> pending_search`` on every scheduler pass, and a wait of
    a few weeks leaves tens of thousands of rows that all say the same thing:
    still waiting.  Adjacent-row dedup cannot see it -- the cycle never repeats
    a row next to itself -- but a high-water mark can: a lap of the loop ends
    where it started, so none of it clears the mark.

    Kept: any step past the furthest point reached so far, anything entering or
    leaving the pipeline (failure, cancellation, adoption, and the retry that
    walks back out of them), and the last event, so the list always ends where
    the task stands right now.  Leaving the pipeline resets the mark, because a
    retry is a fresh run and its way forward is worth watching again.
    """
    kept: List[Any] = []
    mark = -1
    last: Any = None
    for event in events:
        last = event
        to_position = _progress_of(event, "to_state")
        if to_position is None or _progress_of(event, "from_state") is None:
            kept.append(event)
            mark = -1
        elif to_position > mark:
            kept.append(event)
            mark = to_position
    if last is not None and (not kept or kept[-1] is not last):
        kept.append(last)
    return kept


TRANSITIONS = {
    TaskState.PENDING_SEARCH: {TaskState.SEARCHING, TaskState.CANCELLED},
    TaskState.SEARCHING: {
        TaskState.PENDING_SEARCH,
        TaskState.WAITING_RESOURCE,
        TaskState.AWAITING_SELECTION,
        TaskState.PENDING_TRANSFER,
        TaskState.FAILED,
    },
    TaskState.WAITING_RESOURCE: {
        TaskState.PENDING_SEARCH,
        TaskState.AWAITING_SELECTION,
        TaskState.CANCELLED,
    },
    TaskState.AWAITING_SELECTION: {TaskState.PENDING_TRANSFER, TaskState.CANCELLED},
    TaskState.PENDING_TRANSFER: {
        TaskState.PENDING_SEARCH,
        TaskState.TRANSFERRING,
        TaskState.FAILED,
        TaskState.CANCELLED,
    },
    TaskState.TRANSFERRING: {TaskState.PENDING_ORGANIZE, TaskState.FAILED},
    TaskState.PENDING_ORGANIZE: {TaskState.ORGANIZING, TaskState.FAILED},
    TaskState.ORGANIZING: {TaskState.PENDING_ORGANIZE, TaskState.PENDING_STRM, TaskState.FAILED},
    TaskState.PENDING_STRM: {TaskState.GENERATING_STRM, TaskState.FAILED},
    TaskState.GENERATING_STRM: {TaskState.PENDING_STRM, TaskState.PENDING_EMBY, TaskState.FAILED},
    TaskState.PENDING_EMBY: {TaskState.AWAITING_EMBY, TaskState.FAILED},
    TaskState.AWAITING_EMBY: {TaskState.PENDING_EMBY, TaskState.COMPLETED, TaskState.FAILED},
    TaskState.FAILED: {
        TaskState.PENDING_SEARCH,
        TaskState.PENDING_TRANSFER,
        TaskState.TRANSFERRING,
        TaskState.PENDING_ORGANIZE,
        TaskState.PENDING_STRM,
        TaskState.PENDING_EMBY,
        TaskState.CANCELLED,
    },
}

# Reconciliation may settle a task from wherever it stands the moment the
# episode turns up in the library by another route -- a season pack covering
# the whole show, a manual transfer.  The task is not finishing its own work,
# so it does not reach COMPLETED; there is nothing left for it to chase
# either, so it must not stay in the queue.  ADOPTED is terminal: it has no
# entry of its own here.
for _reachable in TRANSITIONS.values():
    _reachable.add(TaskState.ADOPTED)


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").lower()
    return re.sub(r"[^\w\u3400-\u9fff]+", "", normalized)


def normalize_resource_url(value: str) -> str:
    raw = _coerce_known_115_url(value)
    try:
        parts = safe_urlsplit(raw)
        if not parts.scheme:
            return raw
        if parts.scheme.lower() in {"ed2k", "magnet"}:
            # These protocols carry case-sensitive hashes and filenames in
            # their opaque payload; urlsplit would otherwise treat the
            # payload as a hostname and lowercase it.
            return raw
        query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, query, ""))
    except ValueError:
        return raw


def resource_url_hash(value: str) -> str:
    return hashlib.sha256(normalize_resource_url(value).encode("utf-8")).hexdigest()


def normalize_share_url(value: str) -> str:
    """Return the stable identity of a cloud share, excluding its access code."""
    raw = _coerce_known_115_url(value)
    try:
        parts = safe_urlsplit(raw)
        if not parts.scheme:
            return raw
        if parts.scheme.lower() in {"ed2k", "magnet"}:
            return raw
        ignored = {
            "password", "pwd", "passcode", "code", "access_code", "accesscode",
        }
        query = urlencode(
            sorted(
                (key, item)
                for key, item in parse_qsl(parts.query, keep_blank_values=True)
                if key.lower() not in ignored
            )
        )
        return urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), query, "")
        )
    except ValueError:
        return raw


def is_115_share(value: str, *, allow_code115: bool = False) -> bool:
    """Return whether *value* is a supported 115 share URL.

    The host must match ``_115_SHARE_HOSTS`` exactly.  Substring checks against
    the netloc accept lookalikes such as ``evil-115.com.example.net``, so this
    is the only 115 host test the codebase should use.  Callers that also
    accept the ``code115:`` deep link pass ``allow_code115=True``.
    """
    try:
        parts = safe_urlsplit((value or "").strip())
    except ValueError:
        return False
    if allow_code115 and parts.scheme.lower() == "code115":
        return True
    host = (parts.hostname or "").lower()
    return (
        parts.scheme.lower() in {"http", "https"}
        and host in _115_SHARE_HOSTS
        and parts.path.rstrip("/").lower().startswith("/s/")
    )


def preferred_share_url(current: str, incoming: str) -> str:
    """Keep the most useful public host without exposing access codes.

    ``115cdn.com`` is the host returned by current PanSou/115 share records.
    A later observation from that host should replace a legacy ``115.com``
    URL, while ordinary source URLs remain untouched.
    """
    current_clean = normalize_share_url(current)
    incoming_clean = normalize_share_url(incoming)
    try:
        current_host = (safe_urlsplit(current_clean).hostname or "").lower()
        incoming_host = (safe_urlsplit(incoming_clean).hostname or "").lower()
    except ValueError:
        return current_clean or incoming_clean
    if not current_clean:
        return incoming_clean
    # A legacy 115.com URL is still a valid alias.  Normalize it even when
    # there is no newer observation, so old resources and timeline entries do
    # not keep leaking the legacy host.
    legacy_hosts = {
        "115.com", "www.115.com", "115.cn", "www.115.cn",
        "115p.com", "www.115p.com", "anxia.com", "www.anxia.com",
    }
    if current_host in legacy_hosts and current_host != "115cdn.com":
        return urlunsplit(("https", "115cdn.com", safe_urlsplit(current_clean).path,
                           safe_urlsplit(current_clean).query, ""))
    if incoming_host in {"115cdn.com", "www.115cdn.com", "115cdn.cn", "www.115cdn.cn"}:
        if current_host not in {"115cdn.com", "www.115cdn.com", "115cdn.cn", "www.115cdn.cn"}:
            return incoming_clean
    return current_clean


def resource_share_hash(value: str) -> str:
    clean = normalize_share_url(value)
    if is_115_share(clean):
        # 115.com and 115cdn.com are aliases for one share.  Keeping the
        # hostname in the identity created duplicate resources and made an
        # otherwise valid CDN share appear as a different candidate.
        parts = safe_urlsplit(clean)
        query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
        identity = f"115:{parts.path.rstrip('/')}?{query}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()
    if (safe_urlsplit(clean).scheme or "").lower() == "code115":
        parts = safe_urlsplit(clean)
        identity = f"115:{(parts.netloc or parts.path).strip('/')}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def resource_access_code(value: str) -> Optional[str]:
    pairs = parse_qsl(
        safe_urlsplit(_coerce_known_115_url(value)).query, keep_blank_values=True
    )
    keys = {"password", "pwd", "passcode", "code", "access_code", "accesscode", "p"}
    return next((item.strip() for key, item in pairs if key.lower() in keys and item.strip()), None)


def transfer_type_for_url(value: str) -> str:
    """Return the safe 115 ingestion mode for a resource URL."""
    scheme = url_scheme(value)
    if scheme == "ed2k":
        return "ed2k"
    if scheme == "magnet":
        return "magnet"
    return "share"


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


_ED2K_FILE_HASH = re.compile(r"[0-9A-Fa-f]{32}")
_MAGNET_BTIH = re.compile(r"(?:[0-9A-Fa-f]{40}|[A-Za-z2-7]{32})")


def download_link_hash(value: str) -> Optional[str]:
    """Return the info hash an offline-download link carries, lowercased.

    115 keys a cloud-download task by this hash, not by the URL the task was
    submitted with: two links naming the same file differently are one task to
    115, and this is the id its status endpoint answers to.  That makes the
    hash the only way to reach a task 115 says it already has.
    """

    raw = str(value or "").strip()
    scheme = url_scheme(raw)
    if scheme == "ed2k":
        # ed2k://|file|<name>|<size>|<hash>|/ -- same fields as the name above,
        # and the hash is the fifth of them.
        parts = raw.split("|")
        if len(parts) >= 5 and parts[1].lower() == "file":
            if _ED2K_FILE_HASH.fullmatch(parts[4].strip()):
                return parts[4].strip().lower()
        return None
    if scheme == "magnet":
        for key, item in parse_qsl(safe_urlsplit(raw).query, keep_blank_values=True):
            if key.lower() != "xt":
                continue
            token = item.strip()
            if not token.lower().startswith("urn:btih:"):
                continue
            token = token[len("urn:btih:"):]
            if _MAGNET_BTIH.fullmatch(token):
                return token.lower()
    return None


def download_link_size(value: str) -> Optional[int]:
    """Return the byte size an offline-download link declares for its file.

    115 rewrites the name of a file it downloads offline -- spaces vanish --
    so a link whose name carried the season and episode can land as a name
    that carries nothing.  The size the link declares survives that rename,
    and it identifies the one file the link stands for.
    """

    raw = str(value or "").strip()
    scheme = url_scheme(raw)
    if scheme == "ed2k":
        # ed2k://|file|<name>|<size>|<hash>|/ -- the size is the fourth field.
        parts = raw.split("|")
        if len(parts) >= 5 and parts[1].lower() == "file":
            try:
                size = int(parts[3].strip())
            except (TypeError, ValueError):
                return None
            return size if size > 0 else None
        return None
    if scheme == "magnet":
        for key, item in parse_qsl(safe_urlsplit(raw).query, keep_blank_values=True):
            if key.lower() != "xl":
                continue
            try:
                size = int(item.strip())
            except (TypeError, ValueError):
                continue
            if size > 0:
                return size
    return None


def transfer_label(transfer_type: str) -> str:
    return "115 离线下载" if transfer_type in {"ed2k", "magnet"} else "转存"


def resource_url_with_access(value: str, access_code: Optional[str]) -> str:
    clean = normalize_share_url(value)
    if not access_code:
        return clean
    parts = safe_urlsplit(clean)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.append(("password", access_code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def canonical_share_url(current: str, incoming: str = "") -> str:
    """Return the preferred 115 share alias while retaining its access code.

    Resource identity deliberately ignores the host and access code, but the
    browser-facing link must retain the usable code.  Prefer a newer CDN
    observation and fall back to the code carried by either URL.
    """
    current_value = (current or "").strip()
    incoming_value = (incoming or "").strip()
    base = preferred_share_url(current_value, incoming_value)
    access_code = resource_access_code(incoming_value) or resource_access_code(current_value)
    if not access_code and incoming_value and "/" not in incoming_value and "://" not in incoming_value:
        access_code = incoming_value
    return resource_url_with_access(base, access_code)


AUTO_EXCLUSION_WORDS = (
    "预告", "preview", "trailer", "解说", "花絮", "幕后", "音频",
    "有声书", "试看", "枪版", "camrip", "ts版",
)


def has_auto_exclusion(value: str) -> bool:
    source = unicodedata.normalize("NFKC", value or "").lower()
    return any(word in source for word in AUTO_EXCLUSION_WORDS)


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


# An ed2k filename carries spaces and apostrophes, so it cannot be matched by
# a whitespace-terminated pattern.  Anchor on the URI's own pipe structure:
# name, then the mandatory size and 32-hex hash fields.  Declared here because
# both the link extractor and the structure parser need the same boundaries.
ED2K_LINK_PATTERN = (
    r"ed2k://\|file\|[^|\r\n<>]+\|\d+\|[0-9A-Fa-f]{32}\|"
    r"(?:[A-Za-z]=[^|\s<>]*\|)*/?"
)
MAGNET_LINK_PATTERN = r"magnet:\?[^\s<>'\"]+"


# 一条链接从一段文字里被认出来，和这段文字是从 Telegram 抓的还是从人手里
# 贴进来的没有关系。这几个正则和它们的边界规则原本私有在 telegram_source
# 里，而 ED2K/MAGNET 的模式一直在这里——同一件事的正则劈成两半，谁改都得
# 先找齐。搬到一起，Telegram 那边只留 entities / buttons / 按 carrier 去重
# 这些真正属于它的部分。
_SHARE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115p\.com|"
    r"115cdn\.cn|anxia\.com)/s/[A-Za-z0-9_-]+(?:\?[^\s<>'\"]*)?|code115://[A-Za-z0-9_-]+",
    re.I,
)
# A whitespace-terminated match truncated every ed2k link whose filename holds
# a space or apostrophe down to "ed2k://|file|A".  The shared patterns anchor
# on the URI's pipe structure instead, so the same boundaries apply here and in
# the structure parser.
_DOWNLOAD_LINK_RE = re.compile(f"{ED2K_LINK_PATTERN}|{MAGNET_LINK_PATTERN}", re.I)
URL_BOUNDARY_RE = re.compile(r"(?:https?://|code115://)[^\s<>'\"]+", re.I)
_HOSTED_115_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115p\.com|"
    r"115cdn\.cn|anxia\.com)(?:/[^\s<>'\"]*)?",
    re.I,
)
ACCESS_CODE_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|password)\s*[:：=]?\s*([A-Za-z0-9]{4,12})",
    re.I,
)


@dataclass(frozen=True)
class ResourceLinkReference:
    """One normalized resource link observed in a block of text."""

    url: str
    access_code: Optional[str] = None
    carrier: str = "body"
    transfer_type: str = "share"


def clean_link_text(value: Any) -> str:
    """Normalize only presentation artifacts; never resolve external URLs."""
    normalized = unicodedata.normalize("NFKC", html.unescape(str(value or "")))
    return re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", normalized)


def _trim_link_url(value: str) -> str:
    # Captions frequently put a closing punctuation mark right after a hidden
    # URL.  It is presentation text, not part of the share/password query.
    return str(value or "").rstrip("\u3002，；、,.!?！？:：;)]}>")


def nearby_access_code(
    clean: str, start: int, end: int, next_start: int, previous_end: int = 0,
) -> Optional[str]:
    """Find an explicitly-labelled code adjacent to one share only."""
    direct = resource_access_code(clean[start:end])
    if direct:
        return direct
    after = clean[end:next_start][:96]
    before = clean[max(previous_end, start - 96):start]
    match = ACCESS_CODE_RE.search(after)
    if match:
        return match.group(1)
    # A code before a link is only unambiguous when it is the final labelled
    # token immediately before that link.  This prevents the code belonging to
    # the previous URL from leaking to the next one.
    match = re.search(rf"{ACCESS_CODE_RE.pattern}\s*$", before)
    if match:
        return match.group(1)
    return None


def extract_share_references(
    value: Any, carrier: str = "body",
) -> List[ResourceLinkReference]:
    """Every 115 share link in ``value``, each with the code written beside it."""
    clean = clean_link_text(value)
    matches = list(_SHARE_URL_RE.finditer(clean))
    url_boundaries = list(URL_BOUNDARY_RE.finditer(clean))
    references: List[ResourceLinkReference] = []
    for match in matches:
        raw = _trim_link_url(match.group(0))
        url = (
            raw if raw.lower().startswith(("http://", "https://", "code115://"))
            else f"https://{raw}"
        )
        next_start = len(clean)
        previous_end = 0
        for boundary in url_boundaries:
            if boundary.start() > match.start():
                next_start = min(next_start, boundary.start())
            elif boundary.end() <= match.start():
                previous_end = max(previous_end, boundary.end())
        references.append(ResourceLinkReference(
            url=url,
            access_code=(
                resource_access_code(url)
                or nearby_access_code(
                    clean, match.start(), match.end(), next_start, previous_end,
                )
            ),
            carrier=carrier,
            transfer_type="share",
        ))
    return references


_LINK_TOKEN_RE = re.compile(
    r"(?:https?://|code115://|ed2k://|magnet:\?)\S+", re.I,
)


def _describing_text(line: str) -> str:
    """What a line says about a resource once the machinery is taken out.

    A line is left with the words a person wrote -- the title, the season, the
    episode count.  The link itself and the access code beside it describe
    nothing: parsed as a title they produce「https://115.com/s/swzabc 访问码:a1b2」,
    which matches no work and agrees with no subscription.
    """

    cleaned = _LINK_TOKEN_RE.sub(" ", str(line or ""))
    cleaned = ACCESS_CODE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t·|-—:：、,，。")
    return cleaned if len(re.sub(r"[\W_]+", "", cleaned, flags=re.UNICODE)) >= 2 else ""


def link_captions(text: str, url: str) -> List[str]:
    """Every part of a pasted message that might describe one link, best first.

    A channel post is about one work, so the indexer hands the whole caption to
    the structure parser and is right to.  A message pasted by hand is not
    bound by that: 「凡人修仙传 …链接… / 另外 流浪地球2 …链接…」 is an ordinary
    thing to paste, and one shared caption makes the second link claim to be
    the first work.

    Which candidate is right cannot be settled here -- 「第14集补链」 is the
    link's own line and describes only the episode, while 「另外 流浪地球2
    2023」 is also the link's own line and names the work.  So this returns all
    of them in order of how specific they are, and the caller, which knows
    which subscriptions the person named, picks the one that agrees.
    """

    body = str(text or "")
    lines = body.splitlines()
    index = next((i for i, line in enumerate(lines) if url in line), None)
    candidates = []
    if index is not None:
        candidates.append(_describing_text(lines[index]))
        above = lines[:index]
        # 先找上面最近的一行「只有描述、没有链接」的字——那是最常见的写法：
        # 作品名单独一行，底下挂着一串链接。再退一步，才轮到带链接的行。
        candidates.append(next((
            described for described in (
                _describing_text(line) for line in reversed(above)
                if not _LINK_TOKEN_RE.search(line)
            ) if described
        ), ""))
        candidates.append(next((
            described for described in (
                _describing_text(line) for line in reversed(above)
            ) if described
        ), ""))
    # 兜底这一条以前是原文照搬，于是「整段消息只有一条链接」时，认出来的
    # 「作品名」就是那条链接本身——它既冒充不了任何作品（对谁都对不上），又
    # 把带访问码的地址原样带进了回给界面的字段里。和上面几条一样过一次清洗：
    # 一句话都没写就是没写，不该硬凑出一个名字来。
    candidates.append(_describing_text(body[:512]))
    return list(dict.fromkeys(value for value in candidates if value))


def extract_resource_references(
    value: Any, carrier: str = "body",
) -> List[ResourceLinkReference]:
    """Extract 115 shares and 115 offline-download links together.

    An offline link carries no access code: 115 fetches it by hash, and any
    code standing nearby belongs to a share, not to this.
    """
    references = extract_share_references(value, carrier)
    clean = clean_link_text(value)
    for match in _DOWNLOAD_LINK_RE.finditer(clean):
        raw = _trim_link_url(match.group(0))
        transfer_type = transfer_type_for_url(raw)
        if transfer_type not in {"ed2k", "magnet"}:
            continue
        references.append(ResourceLinkReference(
            url=raw, carrier=carrier, transfer_type=transfer_type,
        ))
    return references


def unresolved_115_values(value: Any) -> List[str]:
    """115 URLs that are not shares -- counted, never followed."""
    clean = clean_link_text(value)
    return [
        match.group(0) for match in _HOSTED_115_RE.finditer(clean)
        if not extract_share_references(match.group(0))
    ]


def standalone_access_code(value: Any) -> Optional[str]:
    """A labelled code written in the prose rather than inside a URL."""
    clean = clean_link_text(value)
    url_spans = [match.span() for match in URL_BOUNDARY_RE.finditer(clean)]
    for match in ACCESS_CODE_RE.finditer(clean):
        if any(start <= match.start() and match.end() <= end for start, end in url_spans):
            continue
        return match.group(1)
    return None


_RESOURCE_SEASON_RE = re.compile(r"(?:\bs\s*0*(\d{1,2})\b|第\s*(\d{1,2})\s*季)", re.I)
_RESOURCE_SEASON_RANGE_RE = re.compile(
    r"\bs\s*0*(\d{1,2})\s*[-~至到]\s*s?\s*0*(\d{1,2})\b",
    re.I,
)
_RESOURCE_EPISODE_RANGE_RE = re.compile(
    r"(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\s*[-~至到]\s*(?:e\s*)?0*(\d{1,3})",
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
    r"(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\b|第\s*0*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_CHINESE_EPISODE_RE = re.compile(r"第\s*0*(\d{1,3})\s*[集话]")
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


def parse_resource_structure(value: str) -> ResourceStructure:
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
        whole = _parse_one_work(value)
        return replace(
            whole,
            works=(ResourceWorkCoverage(
                whole.title, whole.coverage_groups, whole.season_guessed,
            ),),
        )
    parsed = [_read_work_segment(segment) for segment in segments]
    named = [
        structure for structure in parsed
        if normalize_title(structure.title)
        and any(group.episodes for group in structure.coverage_groups)
    ]
    if len(named) < 2:
        whole = _parse_one_work(value)
        return replace(
            whole,
            works=(ResourceWorkCoverage(
                whole.title, whole.coverage_groups, whole.season_guessed,
            ),),
        )
    # 顶层各列描述的是「第一部作品」——第一段若连集号都没有（``4K+沧元图S02E63
    # +灵笼S02E09``），就退到第一段说得出集号的，免得整条资源的覆盖凭空消失。
    head = named[0]
    return replace(
        head,
        works=tuple(
            ResourceWorkCoverage(
                structure.title, structure.coverage_groups, structure.season_guessed,
            )
            for structure in parsed
        ),
        # 顶层这一列的意思是「这条标题里有没有凭空造出来的季号」，所以按段取或：
        # 一条 ``灵笼S02E09+沧元图更65集`` 里后半段的季号照样是猜的，闸门要看得见。
        season_guessed=any(structure.season_guessed for structure in parsed),
    )


def _read_work_segment(segment: str) -> ResourceStructure:
    """多作品标题里的一段。集号一个都没读出来时，再看看名字后面那串数字。"""

    structure = _parse_one_work(segment)
    if any(group.episodes for group in structure.coverage_groups):
        return structure
    trailing = _RESOURCE_TRAILING_EPISODE_RE.search(segment)
    if not trailing:
        return structure
    # 写成中文集号而不是 ``E119``：季号没人写出来，而「第 N 集」这种写法在
    # ``_parse_one_work`` 里本来就兜底到第 1 季，和 ``更 N 集`` 是同一条规矩。
    return _parse_one_work(
        _RESOURCE_TRAILING_EPISODE_RE.sub(f" 第{trailing.group(1)}集", segment)
    )


def _parse_one_work(value: str) -> ResourceStructure:
    """一部作品的解析。整串标题、或多作品标题里的一段，走的都是这里。"""

    raw = unicodedata.normalize("NFKC", value or "").strip()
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
    guessed_seasons: set[int] = set()
    up_to_matches = list(_RESOURCE_UP_TO_EPISODE_RE.finditer(raw))
    # Chinese resource posts commonly use “更182集” / “更新至第182集”
    # without an explicit season.  Treat that as the first season's cumulative
    # coverage; “年番4” is an arc label, not a TMDB season marker.
    if default_season is None and up_to_matches:
        default_season = 1
    # 「第 19 话」和「更 182 集」是同一类中文写法，季号一样从不写出来。后者
    # 早就兜底到第一季了，前者却连集号一起丢掉——单集帖因此在覆盖表里是空的，
    # 而没有季号的资源在 classify 那一步会被整条跳过。
    if default_season is None and _RESOURCE_CHINESE_EPISODE_RE.search(raw):
        default_season = 1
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
        resolved_season = int(match.group(1)) if match.group(1) else default_season
        if not resolved_season:
            continue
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
        if not default_season:
            continue
        if not declared_season:
            guessed_seasons.add(default_season)
        start, end = int(match.group(1)), int(match.group(2))
        if abs(end - start) <= 200:
            grouped.setdefault(default_season, set()).update(
                range(min(start, end), max(start, end) + 1)
            )
            group_kinds.setdefault(default_season, "episodes")

    for match in up_to_matches:
        episode_range_spans.append(match.span())
        resolved_season = default_season or 1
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
        resolved_season = int(explicit_season) if explicit_season else default_season
        number = english_episode or chinese_episode
        if resolved_season and number:
            if not explicit_season and not declared_season:
                guessed_seasons.add(resolved_season)
            grouped.setdefault(resolved_season, set()).add(int(number))
            group_kinds.setdefault(resolved_season, "episodes")

    if not any(grouped.values()):
        for match in _RESOURCE_ANIME_EPISODE_RE.finditer(raw):
            if overlaps_url(match.span()):
                continue
            number = int(match.group(1) or match.group(2))
            if not number or number in _RESOURCE_ANIME_EPISODE_FALSE_FRIENDS:
                continue
            resolved_season = default_season or 1
            if not declared_season:
                guessed_seasons.add(resolved_season)
            grouped.setdefault(resolved_season, set()).add(number)
            group_kinds.setdefault(resolved_season, "episodes")

    if not any(grouped.values()):
        bracket_season = default_season or 1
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
    if full and default_season and default_season not in grouped:
        count = int(full.group(1))
        if count <= _MAX_ENUMERATED_EPISODES and not declared_season:
            guessed_seasons.add(default_season)
        if count <= _MAX_ENUMERATED_EPISODES:
            grouped[default_season] = set(range(1, count + 1))
            group_kinds[default_season] = "season_pack"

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
        for value in sorted(grouped)
    )
    # 有任何一段的季号是造出来的，这一份就算「季号存疑」。没解析出覆盖的不算：
    # 那不是「猜错了季号」，是「压根没读出季集」，两回事。
    season_guessed = bool(guessed_seasons) and bool(coverage_groups)
    season = coverage_groups[0].season if coverage_groups else None
    episodes = coverage_groups[0].episodes if coverage_groups else ()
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
    kind = "tv" if coverage_groups or full else ("movie" if _RESOURCE_MOVIE_RE.search(raw) else None)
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
    )


def origin_works_json(structure: ResourceStructure) -> Optional[str]:
    """多作品资源的分段结果，写进 ``resource_origin.structured_works_json``。

    单作品资源写 NULL——这一列的意思就是「这条资源装了不止一部作品」，分类看见
    NULL 就照原来那条路走，2618 条现存资源一个字节都不动。
    """

    if len(structure.works) < 2:
        return None
    return json.dumps(
        [
            {
                "title": work.title,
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
    if source is None or not source.coverage_groups:
        source = parse_resource_structure(_RESOURCE_UP_TO_EPISODE_RE.sub(" ", value))
    return replace(
        base,
        season=source.season,
        episodes=source.episodes,
        coverage_kind=source.coverage_kind,
        coverage_groups=source.coverage_groups,
        # 一条离线链接就是一个文件，一个文件只属于一部作品——caption 里并排提到
        # 的另一部跟它没有关系。
        works=(ResourceWorkCoverage(base.title, source.coverage_groups),),
    )


@dataclass(frozen=True)
class EpisodeKey:
    season: int
    episode: int


class MissingEpisodeCalculator:
    @staticmethod
    def calculate(
        aired: Iterable[Tuple[int, int]],
        present: Iterable[Tuple[int, int]],
        subscribed_seasons: Optional[Sequence[int]] = None,
        start_episode: int = 1,
    ) -> List[EpisodeKey]:
        aired_set = {(int(season), int(episode)) for season, episode in aired}
        present_set = {(int(season), int(episode)) for season, episode in present}
        season_filter = {int(value) for value in subscribed_seasons or [] if int(value) > 0}
        missing = []
        for season, episode in sorted(aired_set - present_set):
            if season_filter and season not in season_filter:
                continue
            if episode < max(1, int(start_episode or 1)):
                continue
            missing.append(EpisodeKey(season, episode))
        return missing


class CandidateMatcher:
    @staticmethod
    def title_matched(value: str, titles: Sequence[str]) -> bool:
        """Whether one of the subscription's titles is spelled out in ``value``.

        Split out so file selection can ask the same question of a single path
        component that candidate matching asks of a whole resource title.
        """

        normalized = normalize_title(value)
        return any(
            normalize_title(title) and normalize_title(title) in normalized
            for title in titles
        )

    @staticmethod
    def evaluate(
        candidate_title: str,
        titles: Sequence[str],
        season: int,
        episode: int,
        media_kind: str,
    ) -> Dict[str, bool]:
        title_matched = CandidateMatcher.title_matched(candidate_title, titles)
        if media_kind == "movie":
            return {
                "title_matched": title_matched,
                "season_matched": True,
                "episode_matched": True,
                "high_confidence": title_matched,
            }

        source = unicodedata.normalize("NFKC", candidate_title or "").lower()
        season_patterns = (
            rf"s0*{season}(?:\D|$)",
            rf"第\s*{season}\s*季",
        )
        episode_patterns = (
            rf"s0*{season}\s*e0*{episode}(?:\D|$)",
            rf"(?:^|\D)e0*{episode}(?:\D|$)",
            rf"第\s*0*{episode}\s*[集话]",
            rf"(?:^|[._\-\s])0*{episode}(?:[._\-\s]|$)",
        )
        season_matched = any(re.search(pattern, source, re.I) for pattern in season_patterns)
        episode_matched = any(re.search(pattern, source, re.I) for pattern in episode_patterns)
        range_matched = False
        for match in re.finditer(
            rf"s0*{season}\s*e0*(\d+)\s*[-~至到]\s*(?:e\s*)?0*(\d+)",
            source,
            re.I,
        ):
            start, end = int(match.group(1)), int(match.group(2))
            if min(start, end) <= episode <= max(start, end):
                range_matched = True
                break
        if season_matched and not range_matched:
            for match in re.finditer(r"全\s*(\d+)\s*[集话]", source, re.I):
                if 1 <= episode <= int(match.group(1)):
                    range_matched = True
                    break
        episode_matched = episode_matched or range_matched
        # An explicit SxxExx marker proves both season and episode.
        explicit = bool(re.search(rf"s0*{season}\s*e0*{episode}(?:\D|$)", source, re.I))
        return {
            "title_matched": title_matched,
            "season_matched": season_matched or explicit or range_matched,
            "episode_matched": episode_matched,
            "high_confidence": title_matched and episode_matched and (season_matched or explicit or range_matched),
        }


class CandidateQuality:
    RESOLUTION_BASE = {"4K": 30, "1080p": 20, "720p": 10}

    @staticmethod
    def inspect(title: str) -> Dict[str, Optional[str]]:
        source = unicodedata.normalize("NFKC", title or "").lower()
        if re.search(r"(?:2160p|\b4k\b|uhd)", source):
            resolution = "4K"
        elif re.search(r"(?:1080p|1080i|\bfhd\b)", source):
            resolution = "1080p"
        elif re.search(r"(?:720p|\bhd\b)", source):
            resolution = "720p"
        else:
            resolution = None

        if re.search(r"(?:dolby[ ._-]*vision|\bdv\b)", source):
            dynamic_range = "Dolby Vision"
        elif re.search(r"(?:hdr10\+?|hdr[ ._-]*vivid|\bhdr\b)", source):
            dynamic_range = "HDR"
        elif re.search(r"\bsdr\b", source):
            dynamic_range = "SDR"
        else:
            dynamic_range = None

        if re.search(r"(?:hevc|x265|h[ ._-]*265)", source):
            codec = "HEVC"
        elif re.search(r"(?:avc|x264|h[ ._-]*264)", source):
            codec = "AVC"
        else:
            codec = None
        return {"resolution": resolution, "video_codec": codec, "dynamic_range": dynamic_range}

    @classmethod
    def score(
        cls,
        title: str,
        preferred_resolution: Optional[str] = None,
        preferred_quality: Optional[str] = None,
    ) -> Dict[str, Any]:
        metadata = cls.inspect(title)
        score = cls.RESOLUTION_BASE.get(metadata.get("resolution") or "", 0)
        if metadata["dynamic_range"] == "Dolby Vision":
            score += 12
        elif metadata["dynamic_range"] == "HDR":
            score += 8
        if metadata["video_codec"] == "HEVC":
            score += 6
        elif metadata["video_codec"] == "AVC":
            score += 3

        wanted_resolution = (preferred_resolution or "").strip().lower()
        if wanted_resolution and metadata["resolution"]:
            score += 100 if metadata["resolution"].lower() == wanted_resolution else -20

        wanted = {
            part.strip().lower()
            for part in re.split(r"[,，]", preferred_quality or "")
            if part.strip()
        }
        actual = {
            str(metadata[key]).lower()
            for key in ("video_codec", "dynamic_range")
            if metadata[key]
        }
        score += 35 * len(wanted & actual)
        return {**metadata, "quality_score": score}


# 破折号后面跟的数字不一定是集号，画质标记也长这样。跟
# ``_RESOURCE_ANIME_EPISODE_FALSE_FRIENDS`` 是同一份名单，理由也是同一个。
_ANIME_EPISODE_FALSE_FRIENDS = {240, 360, 480, 576, 720}


class EpisodeFileMatcher:
    """Scores a single video file against a season/episode task.

    Resource-title matching already happens before transfer. At this stage we
    intentionally rely on explicit episode markers so files such as
    ``Season 01/S01E05.mkv`` work even when the series title is not repeated.
    Combined multi-episode videos are rejected because one cloud file cannot be
    safely moved and renamed for two independent tasks.
    """

    @staticmethod
    def score(value: str, season: int, episode: int) -> int:
        source = unicodedata.normalize("NFKC", value or "").lower()
        if not source:
            return 0

        # 一个破折号两边一带空格，就不再是集数范围，而是 Sonarr 那种
        # ``剧名 - S01E02 - 1080p`` 的分隔符；后面跟着的是画质，不是第二个集号。
        # 所以隔着空格的范围必须把 ``E`` 写出来，紧挨着写才允许省略。
        combined_patterns = (
            r"s\s*0*(\d+)\s*[._ -]*e\s*0*(\d+)(?:\s*[-~至到]\s*e\s*|[-~至到])0*(\d+)",
            r"s\s*0*(\d+)\s*[._ -]*e\s*0*(\d+)\s*e\s*0*(\d+)",
        )
        for pattern in combined_patterns:
            match = re.search(pattern, source, re.I)
            if match and int(match.group(2)) != int(match.group(3)):
                return 0

        explicit = (
            (rf"s\s*0*{season}\s*[._ -]*e\s*0*{episode}(?:\D|$)", 100),
            (rf"(?:^|\D)0*{season}\s*x\s*0*{episode}(?:\D|$)", 95),
            (rf"第\s*0*{season}\s*季.*第\s*0*{episode}\s*[集话]", 95),
        )
        for pattern, score in explicit:
            if re.search(pattern, source, re.I):
                return score

        # Do not accept an episode-only marker when the path explicitly names a
        # different season.
        # 「第19话」是集号，不是第 19 季。旧写法把 ``第`` 和 ``s``/``season`` 归
        # 成一条分支，后面跟任意非数字就算数，于是每一个中文集号都被读成了一个
        # 季号——``[Doomdos] - 将夜 - 第19话`` 声称自己是第 19 季，第 1 季的任务
        # 一律在这里被判零分。``第`` 要成季号，后面必须真的写着「季」。
        seasons = {
            int(value)
            for match in re.finditer(
                r"\b(?:season|s)\s*0*(\d{1,2})(?:\s*季|\D)|第\s*0*(\d{1,2})\s*季",
                source, re.I,
            )
            for value in [match.group(1) or match.group(2)]
        }
        if seasons and season not in seasons:
            return 0
        episode_only = (
            rf"(?:^|\D)e(?:p)?\s*0*{episode}(?:\D|$)",
            rf"第\s*0*{episode}\s*[集话]",
        )
        if any(re.search(pattern, source, re.I) for pattern in episode_only):
            return 75 if season in seasons else 65

        stem = unicodedata.normalize(
            "NFKC", value.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        ).strip().lower()

        # 字幕组把集号挂在破折号后面（``仙逆 Xian Ni - 153``），季号一个字都不
        # 写。``parse_resource_structure`` 已经学会读这种写法，文件名这一侧却没
        # 有——于是资源进得了库、选得中源、下得回来，最后倒在「未找到匹配文件」
        # 上。判据跟 ``_RESOURCE_ANIME_EPISODE_RE`` 保持一致：破折号前面不能是
        # 数字（``4K 1-49`` 是集数范围），后面必须就到词尾或者一个方括号。
        if episode not in _ANIME_EPISODE_FALSE_FRIENDS and re.search(
            rf"(?<!\d)(?<!\d\s)[-–—]\s*0*{episode}\s*(?=[\[(]|$)", stem
        ):
            return 60

        # 115 receives a share into one flat temporary directory, so a file that
        # sat under "凡人修仙传/年番4/" inside the share arrives as "182 4K.mp4"
        # with every bit of series and season context stripped off.  Read the
        # number the stem *starts* with as the file's own claim about which
        # episode it is -- a file named for a different episode still scores
        # zero, and a path that named a conflicting season already returned
        # above, so no season marker is required here.  The number has to be
        # followed by a separator or the end of the stem: "4K" and "1080p" are
        # tags, not episode labels.
        claimed = re.match(r"0*(\d{1,4})(?:[\s._\-\[\]()]|$)", stem)
        if claimed and int(claimed.group(1)) == episode:
            return 50
        return 0

    # 名字里出现的数字就那么几个，集号一定在其中。先把它们收出来，再让上面的
    # 梯子逐个作答，比在 1..2000 上空跑一遍快两个数量级，答案完全一样。
    # 整段数字一起取：``{tmdb-259231}`` 要么整个超出集号上限被排除，要么什么都
    # 不是，切成 ``2592`` 和 ``31`` 反而凭空造出一个像样的集号。
    _NUMBER_RUN_RE = re.compile(r"\d+")

    @classmethod
    def identify(
        cls, value: str, seasons: Sequence[int], max_episode: int = 2000,
    ) -> Optional[Tuple[int, int]]:
        """这个文件自称是第几季第几集——说不清就回 None。

        ``score`` 回答的是「它是不是第 S 季第 E 集」，临时目录里的遗留文件没人
        替它提这个问题，方向正好反过来。所以这里不另写一套解析：把名字里出现
        过的数字当候选集号，仍旧交给同一条梯子打分，取唯一的最高分。多集合并、
        季号冲突、``4K``/``480`` 这些假集号的护栏因此一条不落地继承下来。

        并列就是说不清——同一个名字同时像两集，认错的代价是把别人的一集当成这
        一集删掉，宁可不认。
        """

        if not seasons:
            return None
        source = unicodedata.normalize("NFKC", value or "")
        numbers: Set[int] = set()
        for raw in cls._NUMBER_RUN_RE.findall(source):
            number = int(raw)
            if 1 <= number <= max_episode:
                numbers.add(number)
        best = 0
        winners: List[Tuple[int, int]] = []
        for season in sorted(set(seasons)):
            for episode in sorted(numbers):
                current = cls.score(value, season, episode)
                if not current:
                    continue
                if current > best:
                    best, winners = current, [(season, episode)]
                elif current == best:
                    winners.append((season, episode))
        return winners[0] if len(winners) == 1 else None


# 视频扩展名原本住在 ``app/services/organizer.py``，那个模块要 import
# ``pan115``，而 ``pan115`` 又 import 本模块——判据要给引擎和迁移共用，只能
# 落到最底下这一层。``organizer`` 仍旧导出同名常量，调用方一处不用改。
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m2ts", ".ts", ".rmvb"}

OBSERVED_SEASON_SCAN = 20


def observed_season_from_files(
    files: Sequence[Dict[str, Any]], exclude_season: int
) -> Optional[Tuple[int, List[int]]]:
    """包里的文件自称第几季——众口一词、且不是 ``exclude_season``，才算数。

    判据只用文件名，不用整条路径：临时目录名里带着 ``(2020)``、
    ``{tmdb-107371}`` 这类数字，喂进去只会凭空造出季集号。

    ``EpisodeFileMatcher.identify`` 对「第 174 集」这种不写季号的名字会回
    None（每一季得分相同，说不清），所以平铺的分享不会误报成某一季。

    引擎在转存收尾时调它，v59 迁移在存量的失败任务上也调它——同一份判据，
    不能有两套。
    """

    seasons: Dict[int, Set[int]] = {}
    for item in files:
        name = Path(item.get("path") or item.get("name") or "").name
        if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        identified = EpisodeFileMatcher.identify(name, range(1, OBSERVED_SEASON_SCAN + 1))
        if identified:
            seasons.setdefault(identified[0], set()).add(identified[1])
    if len(seasons) != 1:
        return None
    season, episodes = next(iter(seasons.items()))
    if season == int(exclude_season or 0):
        return None
    return season, sorted(episodes)



def library_status(
    media_kind: str,
    present_count: int,
    missing_count: int,
    airing_status: Optional[str] = None,
) -> str:
    """这部片子现在处于什么阶段——一根轴，缺集优先。

    没有「入库中」这一档。有任务在跑不是一种完整度：将夜卡在等待资源上一个多
    月，「入库中」就挂了一个多月，把它真正的处境——还缺第 20 集——盖掉了。任务
    在跑这件事由任务中心说，这里只说货架上的实情。

    走到这里的剧集都是有订阅、核对过缺集的，所以 TMDB 状态取不到时说它在追更
    有依据：我们确实在替它盯着更新。未订阅的剧没这个依据，见
    ``library_snapshot_status``。
    """
    if present_count == 0:
        return "not_in_library"
    if missing_count > 0:
        return "partial"
    if media_kind == "movie":
        return "complete"
    return "ended" if series_ended(airing_status) else "current_complete"


def library_snapshot_status(
    media_kind: str,
    present_episodes: Iterable[Tuple[int, int]],
    expected_episodes: Optional[Iterable[Tuple[int, int]]],
    airing_status: Optional[str] = None,
) -> str:
    """Return a truthful status for an item that already exists in Emby.

    没有订阅就没人替这部剧数集数，缺不缺集这一问它答不了；但「播完没有」TMDB
    答得了，所以未订阅的剧照样落到 ended / current_complete 上——那两个说的是
    这部剧的播出状态，「我这儿齐不齐」由卡片上的订阅角标另说。
    连播出状态都还没取到时才退回 in_library：这里没有任何依据可以替它断言。
    """
    if media_kind == "movie":
        return "complete"
    present = set(present_episodes)
    expected = set(expected_episodes) if expected_episodes is not None else set()
    if not expected:
        if not present:
            return "not_in_library"
        if not airing_status:
            return "in_library"
        return "ended" if series_ended(airing_status) else "current_complete"
    return library_status(
        media_kind,
        len(present),
        len(expected - present),
        airing_status,
    )

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import (
    parse_qsl, urlencode, urlunsplit,
)
from app.contracts.resources import (
    ED2K_LINK_PATTERN as ED2K_LINK_PATTERN, MAGNET_LINK_PATTERN as MAGNET_LINK_PATTERN,
    ResourceCoverageGroup as ResourceCoverageGroup, ResourceStructure as ResourceStructure,
    ResourceWorkCoverage as ResourceWorkCoverage, download_link_filename as download_link_filename,
    normalize_title as normalize_title, safe_urlsplit as safe_urlsplit, url_scheme as url_scheme,
)
from app.services.resource_parsing import (
    bracket_episode_span,
    file_episode_source,
    parse_resource_structure as parse_resource_structure,
    parse_download_link_structure as parse_download_link_structure,
    origin_works as origin_works, origin_works_json as origin_works_json,
    observed_coverage as observed_coverage, observed_coverage_json as observed_coverage_json,
)


def subscription_titles(subscription: Mapping[str, Any], *, include_tmdb: bool = True) -> list[str]:
    values = [subscription.get("title"), subscription.get("original_title") or subscription.get("originalTitle")]
    values.extend(str(subscription.get("aliases") or "").replace("，", ",").split(","))
    if include_tmdb:
        values.append(subscription.get("tmdb_english_title"))
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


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
    PENDING_DELIVERY = "pending_delivery"
    AWAITING_DELIVERY = "awaiting_delivery"
    COMPLETED = "completed"
    ADOPTED = "adopted"
    FAILED = "failed"
    CANCELLED = "cancelled"


STATE_LABELS = {
    TaskState.PENDING_SEARCH: "待检索",
    TaskState.SEARCHING: "检索中",
    TaskState.WAITING_RESOURCE: "等待资源",
    TaskState.AWAITING_SELECTION: "待选源",
    TaskState.PENDING_TRANSFER: "待转存",
    TaskState.TRANSFERRING: "转存中",
    TaskState.PENDING_ORGANIZE: "待整理",
    TaskState.ORGANIZING: "整理中",
    TaskState.PENDING_STRM: "待生成 STRM",
    TaskState.GENERATING_STRM: "生成中",
    TaskState.PENDING_DELIVERY: "待交付",
    TaskState.AWAITING_DELIVERY: "待确认",
    TaskState.COMPLETED: "已入库",
    TaskState.ADOPTED: "已入库",
    TaskState.FAILED: "失败",
    TaskState.CANCELLED: "已取消",
}


_115_SHARE_HOSTS = {
    "115.com", "www.115.com", "115.cn", "www.115.cn",
    "115cdn.com", "www.115cdn.com", "115cdn.cn", "www.115cdn.cn",
    "115p.com", "www.115p.com", "anxia.com", "www.anxia.com",
}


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
    TaskState.GENERATING_STRM: {TaskState.PENDING_STRM, TaskState.PENDING_DELIVERY, TaskState.FAILED},
    TaskState.PENDING_DELIVERY: {TaskState.AWAITING_DELIVERY, TaskState.FAILED},
    TaskState.AWAITING_DELIVERY: {TaskState.PENDING_DELIVERY, TaskState.COMPLETED, TaskState.FAILED},
    TaskState.FAILED: {
        TaskState.PENDING_SEARCH,
        TaskState.PENDING_TRANSFER,
        TaskState.TRANSFERRING,
        TaskState.PENDING_ORGANIZE,
        TaskState.PENDING_STRM,
        TaskState.PENDING_DELIVERY,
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


# An ed2k filename carries spaces and apostrophes, so it cannot be matched by
# a whitespace-terminated pattern.  Anchor on the URI's own pipe structure:
# name, then the mandatory size and 32-hex hash fields.  Declared here because
# both the link extractor and the structure parser need the same boundaries.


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
        season_filter = {int(value) for value in subscribed_seasons or [] if int(value) >= 0}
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
        name = source.rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0]
        bracket = bracket_episode_span(stem)
        # A single file's claim wins over a pack folder's S01E03-04 label.
        # Generic filenames still inherit explicit coordinates from a folder.
        episode_source = file_episode_source(source)

        # 一个破折号两边一带空格，就不再是集数范围，而是 Sonarr 那种
        # ``剧名 - S01E02 - 1080p`` 的分隔符；后面跟着的是画质，不是第二个集号。
        # 所以隔着空格的范围必须把 ``E`` 写出来，紧挨着写才允许省略。
        combined_patterns = (
            r"s\s*0*(\d+)\s*[._ -]*e\s*0*(\d+)(?:\s*[-~至到]\s*e\s*|[-~至到])0*(\d+)",
            r"s\s*0*(\d+)\s*[._ -]*e\s*0*(\d+)\s*e\s*0*(\d+)",
        )
        for pattern in combined_patterns:
            match = re.search(pattern, episode_source, re.I)
            if match and int(match.group(2)) != int(match.group(3)):
                return 0

        explicit = (
            (rf"s\s*0*{season}\s*[._ -]*e\s*0*{episode}(?:\D|$)", 100),
            (rf"(?:^|\D)0*{season}\s*x\s*0*{episode}(?:\D|$)", 95),
            (rf"第\s*0*{season}\s*季.*第\s*0*{episode}\s*[集话]", 95),
        )
        for pattern, score in explicit:
            if re.search(pattern, episode_source, re.I):
                return score

        # Do not accept an episode-only marker when the path explicitly names a
        # different season.
        # 「第19话」是集号，不是第 19 季。旧写法把 ``第`` 和 ``s``/``season`` 归
        # 成一条分支，后面跟任意非数字就算数，于是每一个中文集号都被读成了一个
        # 季号——``[Doomdos] - 将夜 - 第19话`` 声称自己是第 19 季，第 1 季的任务
        # 一律在这里被判零分。``第`` 要成季号，后面必须真的写着「季」。
        def declared_seasons(text: str) -> Set[int]:
            return {
                int(value)
                for match in re.finditer(
                    r"\b(?:season|s)\s*0*(\d{1,2})(?:\s*季|\D)|第\s*0*(\d{1,2})\s*季",
                    text, re.I,
                )
                for value in [match.group(1) or match.group(2)]
            }
        seasons = declared_seasons(name) or declared_seasons(source)
        if seasons and season not in seasons:
            return 0
        if (seasons == {season} and re.search(rf"第\s*0*{season}\s*季", source)
                and re.search(rf"第\s*0*{episode}\s*[集话]", episode_source)):
            return 95
        episode_only = (
            rf"(?:^|\D)e(?:p)?\s*0*{episode}(?:\D|$)",
            rf"第\s*0*{episode}\s*[集话]",
        )
        if any(re.search(pattern, episode_source, re.I) for pattern in episode_only):
            return 75 if season in seasons else 65
        if bracket is not None:
            declared, first, last = bracket
            if first != last or first != episode or (declared is not None and declared != season):
                return 0
            return 75 if season in seasons or declared == season else 60
        stem = stem.strip()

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


def subscription_includes_episode(subscription: dict, key: Tuple[int, int]) -> bool:
    season = subscription.get("season")
    return (key[0] > 0 if season is None else season == key[0]) and key[1] >= (subscription.get("start_episode") or 1)


def subscription_status(
    media_kind: str, present_count: int, missing_count: int, airing_status: Optional[str] = None,
) -> str:
    if media_kind == "tv":
        if missing_count > 0:
            return "partial"
        if present_count == 0:
            # 未确认有已播集时，订阅继续追更，且没有依据判定已完成。
            return "current_complete"
    return library_status(media_kind, present_count, missing_count, airing_status)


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
    """Return a truthful status for an item that already exists in the local catalog.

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

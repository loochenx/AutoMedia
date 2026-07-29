import hashlib
import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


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
    FAILED = "failed"
    CANCELLED = "cancelled"


STATE_LABELS = {
    TaskState.PENDING_SEARCH: "待搜索",
    TaskState.SEARCHING: "搜索中",
    TaskState.WAITING_RESOURCE: "等待资源入库",
    TaskState.AWAITING_SELECTION: "待人工选源",
    TaskState.PENDING_TRANSFER: "待转存",
    TaskState.TRANSFERRING: "转存中",
    TaskState.PENDING_ORGANIZE: "待整理",
    TaskState.ORGANIZING: "整理中",
    TaskState.PENDING_STRM: "待生成 STRM",
    TaskState.GENERATING_STRM: "生成中",
    TaskState.PENDING_EMBY: "待 Emby 入库",
    TaskState.AWAITING_EMBY: "入库确认中",
    TaskState.COMPLETED: "已入库",
    TaskState.FAILED: "失败",
    TaskState.CANCELLED: "已取消",
}


ACTIVE_STATES = tuple(
    state.value for state in TaskState if state not in {TaskState.COMPLETED, TaskState.CANCELLED}
)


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


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").lower()
    return re.sub(r"[^\w\u3400-\u9fff]+", "", normalized)


def normalize_resource_url(value: str) -> str:
    raw = (value or "").strip()
    try:
        parts = urlsplit(raw)
        if not parts.scheme:
            return raw
        query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, query, ""))
    except ValueError:
        return raw


def resource_url_hash(value: str) -> str:
    return hashlib.sha256(normalize_resource_url(value).encode("utf-8")).hexdigest()


def normalize_share_url(value: str) -> str:
    """Return the stable identity of a cloud share, excluding its access code."""
    raw = (value or "").strip()
    try:
        parts = urlsplit(raw)
        if not parts.scheme:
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


def resource_share_hash(value: str) -> str:
    return hashlib.sha256(normalize_share_url(value).encode("utf-8")).hexdigest()


def resource_access_code(value: str) -> Optional[str]:
    try:
        pairs = parse_qsl(urlsplit(value or "").query, keep_blank_values=True)
    except ValueError:
        return None
    keys = {"password", "pwd", "passcode", "code", "access_code", "accesscode", "p"}
    return next((item.strip() for key, item in pairs if key.lower() in keys and item.strip()), None)


def resource_url_with_access(value: str, access_code: Optional[str]) -> str:
    clean = normalize_share_url(value)
    if not access_code:
        return clean
    parts = urlsplit(clean)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.append(("password", access_code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


AUTO_EXCLUSION_WORDS = (
    "预告", "preview", "trailer", "解说", "花絮", "幕后", "音频",
    "有声书", "试看", "枪版", "camrip", "ts版",
)


def has_auto_exclusion(value: str) -> bool:
    source = unicodedata.normalize("NFKC", value or "").lower()
    return any(word in source for word in AUTO_EXCLUSION_WORDS)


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


_RESOURCE_SEASON_RE = re.compile(r"(?:\bs\s*0*(\d{1,2})\b|第\s*(\d{1,2})\s*季)", re.I)
_RESOURCE_EPISODE_RANGE_RE = re.compile(
    r"(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\s*[-~至到]\s*(?:e\s*)?0*(\d{1,3})",
    re.I,
)
_RESOURCE_EPISODE_RE = re.compile(
    r"(?:s\s*0*(\d{1,2})\s*)?e\s*0*(\d{1,3})\b|第\s*0*(\d{1,3})\s*[集话]",
    re.I,
)
_RESOURCE_FULL_SEASON_RE = re.compile(r"(?:全|完结)\s*(\d{1,3})\s*[集话]", re.I)
_RESOURCE_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_RESOURCE_MOVIE_RE = re.compile(r"(?:电影|\bmovie\b|\bfilm\b)", re.I)
_RESOURCE_NOISE_RE = re.compile(
    r"(?:\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）|"
    r"\bs\s*0*\d{1,2}\s*e\s*0*\d{1,3}(?:\s*[-~至到]\s*(?:e\s*)?0*\d{1,3})?|"
    r"第\s*\d{1,2}\s*季|第\s*\d{1,3}\s*[集话]|(?:全|完结)\s*\d{1,3}\s*[集话]|"
    r"\b(?:19|20)\d{2}\b|\b(?:2160p|1080p|720p|4k|x265|x264|hevc|hdr|dv|webrip|web-dl|bluray)\b)",
    re.I,
)


def parse_resource_structure(value: str) -> ResourceStructure:
    """Extract season/episode coverage without guessing a media identity.

    A declared ``全 N 集`` pack retains both its ``season_pack`` marker and the
    explicit 1..N coverage bound, so it can be shared safely without claiming
    later specials or episodes that were not present in the title.
    """

    raw = unicodedata.normalize("NFKC", value or "").strip()
    season_match = _RESOURCE_SEASON_RE.search(raw)
    season = int(next((part for part in season_match.groups() if part), "0")) if season_match else None
    episodes: set[int] = set()
    range_match = _RESOURCE_EPISODE_RANGE_RE.search(raw)
    if range_match:
        explicit_season = range_match.group(1)
        if explicit_season:
            season = int(explicit_season)
        start, end = int(range_match.group(2)), int(range_match.group(3))
        if abs(end - start) <= 200:
            episodes.update(range(min(start, end), max(start, end) + 1))
    else:
        for match in _RESOURCE_EPISODE_RE.finditer(raw):
            explicit_season, english_episode, chinese_episode = match.groups()
            if explicit_season:
                season = int(explicit_season)
            number = english_episode or chinese_episode
            if number:
                episodes.add(int(number))

    full = _RESOURCE_FULL_SEASON_RE.search(raw)
    if full and season and not episodes and int(full.group(1)) <= 200:
        # A declared "全12集" pack has an observable upper bound.  Keep that
        # bound so a season with later special/extra episodes is never attached
        # to this transfer by accident.
        episodes.update(range(1, int(full.group(1)) + 1))
    coverage_kind = "unknown"
    if season and full:
        coverage_kind = "season_pack"
    elif episodes:
        coverage_kind = "episodes"
    elif season:
        coverage_kind = "season"
    year_match = _RESOURCE_YEAR_RE.search(raw)
    year = int(year_match.group(1)) if year_match else None
    kind = "tv" if season or episodes or full else ("movie" if _RESOURCE_MOVIE_RE.search(raw) else None)
    title = _RESOURCE_NOISE_RE.sub(" ", raw)
    title = re.sub(r"\s+", " ", title).strip(" ._-—") or raw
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
        episodes=tuple(sorted(episode for episode in episodes if episode > 0)),
        coverage_kind=coverage_kind, confidence=min(confidence, 100),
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
    def evaluate(
        candidate_title: str,
        titles: Sequence[str],
        season: int,
        episode: int,
        media_kind: str,
    ) -> Dict[str, bool]:
        normalized_candidate = normalize_title(candidate_title)
        title_matched = any(
            normalize_title(title) and normalize_title(title) in normalized_candidate
            for title in titles
        )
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

        combined_patterns = (
            r"s\s*0*(\d+)\s*[._ -]*e\s*0*(\d+)\s*[-~至到]\s*(?:e\s*)?0*(\d+)",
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
        seasons = {
            int(value)
            for match in re.finditer(r"(?:season|s|第)\s*0*(\d{1,2})(?:\s*季|\D)", source, re.I)
            for value in [match.group(1)]
        }
        if seasons and season not in seasons:
            return 0
        episode_only = (
            rf"(?:^|\D)e(?:p)?\s*0*{episode}(?:\D|$)",
            rf"第\s*0*{episode}\s*[集话]",
        )
        if any(re.search(pattern, source, re.I) for pattern in episode_only):
            return 75 if season in seasons else 65

        stem = value.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if season in seasons and re.fullmatch(rf"0*{episode}", stem.strip()):
            return 50
        return 0


def library_status(
    media_kind: str,
    present_count: int,
    missing_count: int,
    has_active_tasks: bool,
    ended: bool = False,
) -> str:
    if has_active_tasks:
        return "importing"
    if present_count == 0:
        return "not_in_library"
    if missing_count > 0:
        return "partial"
    if media_kind == "movie" or ended:
        return "complete"
    return "current_complete"


def library_snapshot_status(
    media_kind: str,
    present_episodes: Iterable[Tuple[int, int]],
    expected_episodes: Optional[Iterable[Tuple[int, int]]],
    has_active_tasks: bool,
) -> str:
    """Return a truthful status for an item that already exists in Emby.

    An untracked TV item has no reliable TMDB completeness boundary, so it is
    labelled as merely present in Emby instead of claiming it is complete.
    """
    if media_kind == "movie":
        return "complete"
    present = set(present_episodes)
    if expected_episodes is None:
        return "in_library"
    expected = set(expected_episodes)
    if not expected:
        return "in_library"
    return library_status(
        media_kind,
        len(present),
        len(expected - present),
        has_active_tasks,
    )

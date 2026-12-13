"""Read-only filesystem inventory: no jobs, mutations, network or secret creation."""

import hashlib
import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit

from app.contracts.assets import (
    AssetObservation, ExpectedAsset, MediaIdentity, FilesystemInventory,
)
from app.contracts.strm import verify_redirect_signature
from app.contracts.media import TMDB_FOLDER_ID
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.binding import verify_binding


_SEASON_FOLDER = re.compile(r"Season\s+(\d+)", re.I)
_EPISODE = re.compile(r"S(\d{1,3})E(\d{1,4})", re.I)
_EXTRA_EPISODE = re.compile(r"(?:E|EP)\d+", re.I)
_INCOMPLETE = {
    "directory_unavailable", "entry_unavailable", "symlink_not_followed",
    "not_regular_file", "file_unavailable", "file_changed_during_read",
    "root_unavailable", "root_path_unsafe", "root_changed", "scan_limit_exceeded",
    "directory_changed_during_scan",
    "scan_cancelled",
}


def filename_episode(stem: str) -> tuple[int, int] | None:
    """Return only the single episode coordinate accepted by inventory."""
    matches = list(_EPISODE.finditer(stem))
    if not matches:
        return None
    match = matches[0]
    if len(matches) > 1 or _EXTRA_EPISODE.search(stem[match.end():]):
        raise CatalogReadError("multiple_episodes_unsupported")
    return int(match[1]), int(match[2])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _number(value: str | None) -> int | None:
    try:
        return int(value) if value is not None and value.strip() else None
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _Nfo:
    kind: str
    ids: frozenset[int]
    season: int | None
    episode: int | None
    metadata: dict


class FilesystemScanner:
    """One scan object owns its reader/cache; never reuse it across threads."""

    def __init__(
        self, root: Path, *, signing_key: bytes | None = None,
        expected: Mapping[str, ExpectedAsset] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.root = root.absolute()
        self.signing_key = signing_key
        self.expected = expected or {}
        self.cancel_check = cancel_check or (lambda: False)
        self.issues: list[dict[str, str]] = []
        self.nfo_cache: dict[str, _Nfo | CatalogReadError] = {}

    def observe_file(self, ref: str, *, binding: dict) -> AssetObservation:
        """Verify one file and its finite NFO ancestors without enumerating a tree."""
        path = PurePosixPath(ref)
        if path.is_absolute() or '..' in path.parts or len(path.parts) > 64:
            raise CatalogReadError('file_path_unsafe')
        self.issues = []
        self.nfo_cache = {}
        candidates = {path.with_suffix('.nfo'), path.parent/'movie.nfo'}
        candidates.update(directory/'tvshow.nfo' for directory in (path.parent, *path.parent.parents))
        with RootReader(self.root, cancel_check=self.cancel_check) as reader:
            self.reader = reader
            verify_binding(reader, binding)
            self.nfo_refs = {str(candidate) for candidate in candidates if reader.exists(str(candidate))}
            value = self._observe(ref)
            if not reader.unchanged() or not reader.directories_unchanged():
                raise CatalogReadError('directory_changed_during_scan')
            verify_binding(reader, binding)
            return value

    def scan(self) -> FilesystemInventory:
        started = _now()
        self.issues = []
        self.nfo_cache = {}
        assets: list[AssetObservation] = []
        nfo_count = 0
        try:
            with RootReader(self.root, cancel_check=self.cancel_check) as reader:
                self.reader = reader
                files = reader.files(self.issues)
                self.nfo_refs = {ref for ref in files if ref.lower().endswith(".nfo")}
                nfo_count = len(self.nfo_refs)
                for ref in sorted(files):
                    if self.cancel_check():
                        raise CatalogReadError("scan_cancelled")
                    if ref.lower().endswith(".strm"):
                        assets.append(self._observe(ref))
                if not reader.unchanged():
                    self._issue(".", "root_changed")
                if not reader.directories_unchanged():
                    self._issue(".", "directory_changed_during_scan")
        except CatalogReadError as exc:
            self._issue(".", exc.reason)
        return FilesystemInventory(
            str(self.root), started, _now(),
            not any(issue["reason"] in _INCOMPLETE for issue in self.issues),
            nfo_count, assets, self.issues,
        )

    def _issue(self, ref: str, reason: str) -> None:
        item = {"path": ref, "reason": reason}
        if item not in self.issues:
            self.issues.append(item)

    def _nfo(self, ref: PurePosixPath) -> _Nfo | None:
        name = str(ref)
        if name not in self.nfo_refs:
            return None
        cached = self.nfo_cache.get(name)
        if isinstance(cached, CatalogReadError):
            raise cached
        if cached is not None:
            return cached
        try:
            data = self.reader.read(name, 1048576).data.decode("utf-8-sig")
            if "<!DOCTYPE" in data.upper() or "<!ENTITY" in data.upper():
                raise CatalogReadError("nfo_entities_not_allowed")
            root = ElementTree.fromstring(data)
            if root.tag not in {"movie", "tvshow", "episodedetails", "season"}:
                raise CatalogReadError("nfo_type_unsupported")
            ids = {
                value for value in (
                    _number(root.findtext("tmdbid")),
                    *(_number(v.text) for v in root.findall("uniqueid") if v.get("type") == "tmdb"),
                ) if value is not None and value > 0
            }
            result = _Nfo(
                root.tag, frozenset(ids), _number(root.findtext("season")),
                _number(root.findtext("episode")),
                {key: (root.findtext(tag) or "").strip()[:limit] for key, tag, limit in (
                    ("title", "title", 500), ("original_title", "originaltitle", 500),
                    ("overview", "plot", 8000), ("poster_url", "thumb", 2048),
                    ("production_year", "year", 4), ("runtime_minutes", "runtime", 5),
                )},
            )
            self.nfo_cache[name] = result
            return result
        except (UnicodeError, ElementTree.ParseError):
            error = CatalogReadError("nfo_invalid")
        except CatalogReadError as exc:
            error = exc
        self.nfo_cache[name] = error
        self._issue(name, error.reason)
        raise error

    def _ownership(self, data: bytes) -> tuple[str, str]:
        try:
            content = data.decode("utf-8-sig").strip()
            if not content or len(content.splitlines()) != 1:
                raise CatalogReadError("invalid_strm_content")
            url = urlsplit(content)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
                raise CatalogReadError("invalid_strm_target")
            port = url.port
            if port is not None and port < 1:
                raise CatalogReadError("invalid_strm_target")
            if url.path.rstrip("/") != "/redirect":
                return "external", "external"
            query = parse_qs(url.query)
            if any(len(query.get(key, [])) != 1 for key in ("path", "pickcode", "driveId", "sig")):
                raise CatalogReadError("ambiguous_strm_target")
            path, pickcode, drive_id, signature = (query[key][0] for key in ("path", "pickcode", "driveId", "sig"))
            if not path.startswith("/") or ".." in PurePosixPath(path).parts or not pickcode or not drive_id:
                raise CatalogReadError("invalid_strm_target")
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", signature):
                raise CatalogReadError("invalid_strm_signature")
            if self.signing_key is None:
                return "unverified", "signature_unchecked"
            if not verify_redirect_signature(path, pickcode, drive_id, signature, self.signing_key):
                raise CatalogReadError("invalid_strm_signature")
            return "managed", "verified"
        except (UnicodeError, ValueError) as exc:
            if isinstance(exc, CatalogReadError):
                raise
            raise CatalogReadError("invalid_strm_content") from None

    def _identity(self, ref: str, ownership: str, sha256: str) -> tuple[MediaIdentity, str]:
        path = PurePosixPath(ref)
        parent = path.parent
        receipt = self.expected.get(ref)
        if receipt is not None and sha256 != receipt.sha256:
            raise CatalogReadError("task_file_changed")
        movie = self._nfo(parent / "movie.nfo")
        show = None
        for directory in (parent, *parent.parents):
            candidate = self._nfo(directory / "tvshow.nfo")
            if candidate is not None:
                show = candidate
                break
        episode_nfo = self._nfo(path.with_suffix(".nfo"))
        if movie is not None and movie.kind != "movie":
            raise CatalogReadError("identity_conflict")
        if show is not None and show.kind != "tvshow":
            raise CatalogReadError("identity_conflict")
        if movie is not None and show is not None:
            raise CatalogReadError("identity_conflict")
        season_folder = _SEASON_FOLDER.fullmatch(parent.name)
        named_episode = filename_episode(path.stem)
        folder_ids = {
            int(match[1]) for directory in (parent, *parent.parents)
            for match in TMDB_FOLDER_ID.finditer(directory.name)
        }
        ids = set(folder_ids)
        source = "folder_convention"
        if movie:
            ids.update(movie.ids)
            source = "movie_nfo"
        if show:
            ids.update(show.ids)
            source = "tvshow_nfo"
        if receipt:
            ids.add(receipt.identity.tmdb_id)
            source = "task_receipt"
        if len(ids) > 1:
            raise CatalogReadError("identity_conflict")
        if not ids or next(iter(ids)) <= 0:
            raise CatalogReadError("identity_missing")
        tmdb_id = next(iter(ids))
        is_tv = show is not None or season_folder is not None or (
            episode_nfo is not None and episode_nfo.kind == "episodedetails"
        ) or (receipt is not None and receipt.identity.kind == "tv")
        if is_tv:
            if movie:
                raise CatalogReadError("identity_conflict")
            numbers = set()
            if named_episode is not None:
                numbers.add(named_episode)
            if episode_nfo is not None:
                if episode_nfo.kind != "episodedetails":
                    raise CatalogReadError("identity_conflict")
                if episode_nfo.season is not None and episode_nfo.episode is not None:
                    numbers.add((episode_nfo.season, episode_nfo.episode))
            if receipt:
                if receipt.identity.kind != "tv":
                    raise CatalogReadError("identity_conflict")
                assert receipt.identity.season is not None
                assert receipt.identity.episode is not None
                numbers.add((receipt.identity.season, receipt.identity.episode))
            if len(numbers) > 1:
                raise CatalogReadError("identity_conflict")
            if not numbers:
                raise CatalogReadError("episode_identity_missing")
            season, episode = next(iter(numbers))
            if season_folder is not None and season != int(season_folder[1]):
                raise CatalogReadError("identity_conflict")
            try:
                identity = MediaIdentity("tv", tmdb_id, season, episode)
            except ValueError:
                raise CatalogReadError("episode_identity_missing") from None
        else:
            if not movie and not receipt and (ownership != "managed" or named_episode):
                raise CatalogReadError("identity_missing")
            identity = MediaIdentity("movie", tmdb_id)
        if receipt is not None and identity != receipt.identity:
            raise CatalogReadError("identity_conflict")
        return identity, source

    def _metadata(self, ref: str, identity: MediaIdentity) -> dict:
        path = PurePosixPath(ref)
        if identity.kind == "movie":
            nfo = self._nfo(path.parent / "movie.nfo") or self._nfo(path.with_suffix(".nfo"))
        else:
            nfo = next((item for parent in (path.parent, *path.parent.parents)
                        if (item := self._nfo(parent / "tvshow.nfo")) is not None), None)
        metadata = dict(nfo.metadata) if nfo else {}
        if identity.kind == "tv":
            episode = self._nfo(path.with_suffix(".nfo"))
            if episode:
                metadata["episode_title"] = episode.metadata.get("title", "")
        return metadata

    def _observe(self, ref: str) -> AssetObservation:
        sha256, size, mtime_ns, ownership = "", 0, 0, "unverified"
        try:
            read = self.reader.read(ref, 65536)
            sha256, size, mtime_ns = hashlib.sha256(read.data).hexdigest(), read.size, read.mtime_ns
            ownership, status = self._ownership(read.data)
            try:
                identity, source = self._identity(ref, ownership, sha256)
            except CatalogReadError as exc:
                self._issue(ref, exc.reason)
                return AssetObservation(ref, sha256, size, mtime_ns, "unidentified", ownership, None, "")
            return AssetObservation(ref, sha256, size, mtime_ns, status, ownership, identity, source,
                                    self._metadata(ref, identity))
        except CatalogReadError as exc:
            self._issue(ref, exc.reason)
            return AssetObservation(ref, sha256, size, mtime_ns, "invalid", ownership, None, "")

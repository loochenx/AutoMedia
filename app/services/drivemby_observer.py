"""File evidence isolated from production task completion and remote inventory."""

import asyncio
import hashlib
import os
import re
import stat
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from app.config import AppPaths
from app.services.drivemby import DrivembyClient, DrivembyError, USER_AGENT, relative_path
from app.services.video_size_evidence import VideoSizeEvidence, VideoSizeEvidenceError, VideoSizeProof


_DEFAULT_EVIDENCE = object()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _origin(parts) -> tuple[str, str]:
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0
        or parts.username is not None or parts.password is not None):
        raise ValueError("invalid origin")
    host = parts.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    return parts.scheme, f"{host}:{parts.port or (443 if parts.scheme == 'https' else 80)}"


def authority(value: str) -> tuple[str, str]:
    try:
        parts = urlsplit(value)
        result = _origin(parts)
        if (parts.path not in ("", "/")
            or parts.query or parts.fragment):
            raise ValueError
    except (ValueError, TypeError):
        raise DrivembyError("invalid_nas_binding_url") from None
    return result


@dataclass(frozen=True)
class NasBinding:
    source_id: str
    local_root: Path
    file_base_url: str
    redirect_from: str
    redirect_to: str
    file_probe_url: str | None = None
    entry_mode: str = "gateway"

    def __post_init__(self):
        if (not self.source_id or not self.local_root.is_absolute()
            or self.entry_mode not in ("gateway", "agent-direct")):
            raise DrivembyError("invalid_nas_binding")
        for value in (self.file_base_url, self.redirect_from, self.redirect_to):
            authority(value)
        if self.file_probe_url:
            authority(self.file_probe_url)
        if self.entry_mode == "agent-direct" and not self.file_probe_url:
            raise DrivembyError("private_agent_probe_required")

    def redirect_target(self, raw: bytes) -> str:
        try:
            value = raw.decode("utf-8").strip()
            parts = urlsplit(value)
            origin = _origin(parts)
            if self.entry_mode == "agent-direct":
                if origin not in (authority(self.redirect_from), authority(self.redirect_to)):
                    raise ValueError
            elif origin == authority(self.redirect_from):
                target = urlsplit(self.redirect_to)
                scheme, netloc = target.scheme, target.netloc
                value = urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))
                parts = urlsplit(value)
            if ((self.entry_mode == "gateway" and _origin(parts) != authority(self.redirect_to))
                or parts.username or parts.password or parts.fragment or parts.path != "/redirect"
                or any(ord(c) <= 32 for c in value)):
                raise ValueError
        except (ValueError, UnicodeError):
            raise DrivembyError("unexpected_strm_target") from None
        return value


@dataclass(frozen=True)
class FileExpectation:
    task_id: str
    source_id: str
    tmdb_id: int
    kind: str
    season: int
    episode: int
    ref: str
    sha256: str
    written_at: str

    def validate(self, binding: NasBinding) -> None:
        relative_path(self.ref)
        if (self.source_id != binding.source_id or self.kind not in ("movie", "tv")
            or not isinstance(self.tmdb_id, int) or isinstance(self.tmdb_id, bool) or self.tmdb_id <= 0
            or not isinstance(self.season, int) or not isinstance(self.episode, int)
            or self.season < 0 or self.episode < 0 or not self.ref.lower().endswith(".strm")
            or not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256)
            or (self.kind == "tv" and self.episode == 0)
            or (self.kind == "movie" and (self.season != 0 or self.episode != 0))):
            raise DrivembyError("invalid_expected_file")
        try:
            stamp = datetime.fromisoformat(self.written_at)
            if stamp.tzinfo is None:
                raise ValueError
        except (ValueError, TypeError):
            raise DrivembyError("expected_write_time_missing") from None

    @classmethod
    def from_task(cls, task: dict, binding: NasBinding):
        """Historical tasks with no write-time hash remain pending; never backfill."""
        try:
            path = Path(task.get("local_strm_path") or "")
            ref = str(path.relative_to(binding.local_root))
            result = cls(str(task["id"]), binding.source_id, int(task["tmdb_id"]), task["media_kind"],
                         int(task.get("season") or 0), int(task.get("episode") or 0), ref,
                         task.get("strm_expected_sha256") or "", task.get("strm_written_at") or "")
        except (ValueError, TypeError, KeyError):
            raise DrivembyError("task_file_receipt_missing") from None
        result.validate(binding)
        return result


def read_strm(binding: NasBinding, expected: FileExpectation) -> bytes:
    root = binding.local_root.resolve()
    path = root / relative_path(expected.ref)
    # No symlink aliases, directories or files outside the explicitly bound tree.
    if path.resolve() != path or root not in path.parents:
        raise DrivembyError("file_path_unsafe")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                raise DrivembyError("invalid_strm_file")
            data = stream.read(65537)
            if len(data) > 65536:
                raise DrivembyError("invalid_strm_file")
            return data
    except OSError:
        raise DrivembyError("file_unavailable") from None


@dataclass(frozen=True)
class ObservationResult:
    source_id: str
    task_id: str
    status: str
    reason: str
    observed_at: str
    ref: str
    expected_sha256: str
    item_id: str = ""
    media_source_id: str = ""
    catalog_size: int = 0
    retry_after: int | None = None
    size_generation: str | None = None
    entry_mode: str = "gateway"

    def to_dict(self) -> dict:
        return {**asdict(self), "provider": "drivemby", "server_id": "drivemby.com", "mode": "observation",
                "task_state_changed": False, "followed_redirect": False,
                "public_playback_verified": False,
                "proof": "agent-raw-strm" if self.entry_mode == "agent-direct" else "gateway-redirect"}


class DrivembyObserver:
    def __init__(self, client: DrivembyClient, binding: NasBinding, *,
                 file_transport: httpx.AsyncBaseTransport | None = None,
                 evidence_path: Path | None | object = _DEFAULT_EVIDENCE,
                 signing_key_path: Path | None = None,
                 evidence_clock: Callable[[], float] | None = None):
        self.client, self.binding, self.file_transport = client, binding, file_transport
        if evidence_path is _DEFAULT_EVIDENCE:
            evidence_path = AppPaths.ROOT / "video-size-evidence" / "active.json"
        if evidence_path is not None and not isinstance(evidence_path, Path):
            raise TypeError("invalid_evidence_path")
        self.size_evidence = None if evidence_path is None else VideoSizeEvidence(
            evidence_path,
            signing_key_path or AppPaths.STRM_KEY,
            **({"clock": evidence_clock} if evidence_clock is not None else {}),
        )

    async def confirm(self, expected: FileExpectation, *,
                      reader: Callable[[], Awaitable[bytes]] | None = None) -> ObservationResult:
        """All checks required. No refresh, state transition or 115 operation."""
        chosen = None
        try:
            expected.validate(self.binding)

            async def read() -> bytes:
                data = await reader() if reader else await asyncio.to_thread(read_strm, self.binding, expected)
                if not isinstance(data, bytes) or not data or len(data) > 65536 or digest(data) != expected.sha256:
                    raise DrivembyError("local_content_mismatch")
                return data

            async def required_catalog_proof(data: bytes) -> VideoSizeProof:
                if self.size_evidence is None:
                    return VideoSizeProof(len(data), "strm")
                try:
                    proof = await asyncio.to_thread(
                        self.size_evidence.lookup, self.binding.local_root, expected.ref, data,
                    )
                    return proof
                except VideoSizeEvidenceError as exc:
                    raise DrivembyError(exc.code) from None

            raw = await read()
            required_proof = await required_catalog_proof(raw)
            required_size = required_proof.size
            target_hash = digest(self.binding.redirect_target(raw).encode())
            files = await self.client.catalog(expected.tmdb_id, expected.kind)
            matches = [f for f in files if f.ref == expected.ref and f.season == expected.season
                       and f.episode <= expected.episode <= f.episode_end]
            if not matches:
                raise DrivembyError("source_missing")
            if len(matches) != 1 and self.binding.entry_mode == "gateway":
                raise DrivembyError("source_ambiguous")
            if len(matches) > 8:
                raise DrivembyError("source_ambiguous")
            if any(f.size != required_size for f in matches):
                raise DrivembyError("catalog_size_pending")
            if len({(f.item_id, f.season, f.episode, f.episode_end) for f in matches}) != 1:
                raise DrivembyError("source_ambiguous")
            verified = []
            # A private Agent verifies each candidate's token and raw STRM;
            # matching filenames alone cannot collapse two different sources.
            async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False,
                                         transport=self.file_transport) as http:
                for candidate in sorted(matches, key=lambda f: f.source_id):
                    source = await self.client.playback_source(candidate.item_id, candidate.source_id)
                    url = source.get("Path") or source.get("DirectStreamUrl")
                    if not isinstance(url, str):
                        raise DrivembyError("file_entry_missing")
                    parts = urlsplit(url)
                    segments = unquote(parts.path).split("/", 4)
                    if (parts.username is not None or parts.password is not None or parts.query or parts.fragment
                        or len(segments) != 5 or segments[0:2] != ["", "f"]
                        or not segments[2].isdigit() or not segments[3] or segments[4] != expected.ref):
                        raise DrivembyError("file_entry_identity_mismatch")
                    if _origin(parts) != authority(self.binding.file_base_url):
                        if len(matches) > 1 and self.binding.entry_mode == "agent-direct":
                            continue  # WAN is a separate playback line, not a LAN probe target.
                        raise DrivembyError("file_entry_identity_mismatch")
                    supplied = source.get("RequiredHttpHeaders") or {}
                    if (not isinstance(supplied, dict)
                        or any(not isinstance(k, str) or k.lower() != "user-agent" for k in supplied)
                        or any(not isinstance(v, str) or "\r" in v or "\n" in v for v in supplied.values())):
                        raise DrivembyError("unsupported_file_headers")
                    headers = {"User-Agent": USER_AGENT, **supplied}
                    probe_url = url
                    if self.binding.file_probe_url:
                        scheme, netloc = authority(self.binding.file_probe_url)
                        probe_url = urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))
                        headers["Host"] = parts.netloc
                    # No cloud credentials, environment proxy or redirect following.
                    async with http.stream("HEAD", probe_url, headers=headers) as response:
                        if response.status_code != 302:
                            raise DrivembyError("file_entry_not_302")
                        if digest(response.headers.get("Location", "").encode()) != target_hash:
                            raise DrivembyError("redirect_content_mismatch")
                    verified.append(candidate)
            if not verified:
                raise DrivembyError("file_entry_identity_mismatch")
            chosen = verified[0]
            # A file changing during the cloud/HEAD sequence cannot confirm the old receipt.
            final_raw = await read()
            final_proof = await required_catalog_proof(final_raw)
            if final_proof.revision != required_proof.revision:
                raise DrivembyError("active_size_evidence_changed")
            if chosen.size != final_proof.size:
                raise DrivembyError("catalog_size_pending")
            result = self._result(expected, "confirmed", "file_evidence_matches", chosen)
            from dataclasses import replace
            return replace(result, size_generation=final_proof.revision.pointer_sha256
                           if final_proof.revision and final_proof.revision.generation else None)
        except DrivembyError as exc:
            return self._result(expected, "pending", exc.code, chosen, exc.retry_after)
        except (httpx.HTTPError, OSError):
            return self._result(expected, "pending", "file_entry_unavailable", chosen)
        except (ValueError, TypeError):
            return self._result(expected, "pending", "invalid_file_evidence", chosen)

    def _result(self, expected, status, reason, chosen, retry_after=None) -> ObservationResult:
        return ObservationResult(self.binding.source_id, expected.task_id, status, reason,
                            datetime.now(timezone.utc).isoformat(), expected.ref, expected.sha256,
                            chosen.item_id if chosen else "", chosen.source_id if chosen else "",
                            chosen.size if chosen else 0, retry_after, entry_mode=self.binding.entry_mode)

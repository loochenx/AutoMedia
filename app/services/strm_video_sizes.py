"""Collect account-bound source video sizes for signed local STRM files.

This module deliberately owns no provider client and persists nothing.  The
caller supplies a directory-listing coordinator and decides whether a complete
manifest is eligible for publication.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from app.file_work import file_io
from app.contracts.strm import verify_redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader

MAX_LOCAL_ENTRIES = 100_000
MAX_STRM_FILES = 100_000
MAX_CLOUD_DIRECTORIES = 10_000
MAX_CLOUD_FILES_PER_DIRECTORY = 100_000
MAX_CLOUD_FILES_TOTAL = 1_000_000
MAX_STRM_BYTES = 65_536
MAX_INT64 = (1 << 63) - 1
EVIDENCE_TTL = timedelta(days=30)


class CloudFile(Protocol):
    """The provider fields required from a coordinator directory listing."""

    id: str
    path: str
    size: int
    is_directory: bool
    pickcode: str | None


ListDirectory = Callable[[str, str], Awaitable[Sequence[CloudFile]]]
Checkpoint = Callable[[], None]
Progress = Callable[[int, int], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class VideoPointer:
    drive_id: str
    pickcode: str
    cloud_path: str
    parent: str


@dataclass(frozen=True, slots=True)
class _LocalEvidence:
    read: FileRead
    sha256: str
    pointer: VideoPointer | None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_video_pointer(
    raw: bytes, key: bytes, drive_ids: frozenset[str]
) -> VideoPointer:
    try:
        text = raw.decode("utf-8-sig").strip()
        if not text or len(text.splitlines()) != 1:
            raise CatalogReadError("invalid_strm_content")
        parts = urlsplit(text)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.fragment
            or parts.path != "/redirect"
        ):
            raise CatalogReadError("invalid_strm_target")
        # Accessing port also rejects malformed authority values such as :abc.
        _ = parts.port
        query = parse_qs(parts.query, keep_blank_values=True)
        fields = ("path", "pickcode", "driveId", "sig")
        if set(query) != set(fields) or any(len(query[name]) != 1 for name in fields):
            raise CatalogReadError("ambiguous_strm_target")
        cloud_path, pickcode, drive_id, signature = (query[name][0] for name in fields)
        cloud = PurePosixPath(cloud_path)
        if (
            not cloud_path.startswith("/")
            or not cloud.name
            or ".." in cloud.parts
            or "\x00" in cloud_path
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pickcode)
            or drive_id not in drive_ids
        ):
            raise CatalogReadError("unverified_strm_target")
        if not verify_redirect_signature(cloud_path, pickcode, drive_id, signature, key):
            raise CatalogReadError("invalid_strm_signature")
        return VideoPointer(drive_id, pickcode, cloud_path, str(cloud.parent))
    except CatalogReadError:
        raise
    except (UnicodeError, ValueError):
        raise CatalogReadError("invalid_strm_content") from None


def _issue(ref: str, reason: str) -> dict[str, str]:
    # Never include URL, query values, provider responses, or exception text.
    return {"ref": ref, "reason": reason}


def _positive_int64(value: object) -> bool:
    return type(value) is int and 0 < value <= MAX_INT64


def _freeze_selected_refs(selected_refs: set[str] | None) -> frozenset[str] | None:
    if selected_refs is None:
        return None
    if not isinstance(selected_refs, set):
        raise ValueError("invalid_selected_refs")
    if len(selected_refs) > MAX_STRM_FILES:
        raise CatalogReadError("selected_ref_limit_exceeded")
    frozen = frozenset(selected_refs)
    for ref in frozen:
        if not isinstance(ref, str):
            raise ValueError("invalid_selected_refs")
        path = PurePosixPath(ref)
        if (
            not ref
            or path.is_absolute()
            or ".." in path.parts
            or not path.name
            or "\x00" in ref
            or "\\" in ref
            or any(ord(char) < 32 or ord(char) == 127 for char in ref)
            or str(path) != ref
            or path.suffix.lower() != ".strm"
        ):
            raise ValueError("invalid_selected_refs")
    return frozen


def _matching_source(
    files: Sequence[CloudFile], pointer: VideoPointer,
) -> tuple[CloudFile | None, str | None]:
    valid_files = [
        item
        for item in files
        if item.is_directory is False
        and isinstance(item.id, str)
        and bool(item.id)
    ]
    identities = [
        item
        for item in valid_files
        if item.path == pointer.cloud_path
        and item.pickcode == pointer.pickcode
    ]
    if not identities:
        same_pickcode = [
            item for item in valid_files if item.pickcode == pointer.pickcode
        ]
        same_path = [
            item for item in valid_files if item.path == pointer.cloud_path
        ]
        if same_pickcode and same_path:
            return None, "source_file_conflict"
        if len(same_pickcode) == 1:
            return None, "source_path_mismatch"
        if len(same_path) == 1:
            return None, "source_identity_changed"
        if same_pickcode or same_path:
            return None, "source_file_conflict"
        return None, "source_file_missing"
    if len(identities) != 1:
        return None, "source_file_conflict"
    source = identities[0]
    if not _positive_int64(source.size):
        return None, "source_size_invalid"
    return source, None


def _entry(ref: str, evidence: _LocalEvidence, video_size: int) -> dict[str, Any]:
    pointer = evidence.pointer
    if pointer is None:  # pragma: no cover - protected by the caller
        raise RuntimeError("pointer_required")
    identity = (pointer.drive_id + "\x00" + pointer.pickcode).encode("utf-8")
    return {
        "ref": ref,
        "strm_sha256": evidence.sha256,
        "cloud_identity_digest": _sha256(identity),
        "strm_size_bytes": evidence.read.size,
        "video_size_bytes": video_size,
        "mtime": evidence.read.mtime_ns // 1_000_000_000,
    }


async def collect_video_sizes(
    root: Path,
    key: bytes,
    drive_ids: set[str],
    list_directory: ListDirectory,
    *,
    selected_refs: set[str] | None = None,
    checkpoint: Checkpoint | None = None,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Return a bounded evidence manifest without writing media or application state.

    Provider and cancellation failures from callbacks intentionally propagate.
    A returned manifest is publishable only when its ``complete`` field is true.
    """

    if not isinstance(root, Path):
        raise TypeError("root_must_be_path")
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("invalid_signing_key")
    if any(not isinstance(drive_id, str) or not drive_id for drive_id in drive_ids):
        raise ValueError("invalid_drive_ids")
    frozen_selected = _freeze_selected_refs(selected_refs)
    frozen_key = bytes(key)
    frozen_drives = frozenset(drive_ids)
    collection_observed = datetime.now(timezone.utc)
    check = checkpoint or (lambda: None)
    issues: list[dict[str, str]] = []
    evidence_by_ref: dict[str, _LocalEvidence] = {}
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    entries_by_ref: dict[str, dict[str, Any]] = {}
    entry_times_by_ref: dict[str, dict[str, str]] = {}
    listed_directories = 0
    cloud_files_seen = 0

    check()
    with RootReader(root, max_entries=MAX_LOCAL_ENTRIES) as reader:
        reader_issues: list[dict[str, str]] = []
        def enumerate_refs() -> list[str]:
            return [ref for ref in reader.files(reader_issues) if ref.lower().endswith(".strm")]

        refs = await file_io(enumerate_refs)
        issues.extend(
            _issue(item.get("path", "."), item.get("reason", "local_scan_failed"))
            for item in reader_issues
        )
        if len(refs) > MAX_STRM_FILES:
            raise CatalogReadError("strm_file_limit_exceeded")
        target_refs = set(refs) if frozen_selected is None else set(refs) & frozen_selected
        if frozen_selected is not None:
            for ref in sorted(frozen_selected - set(refs)):
                issues.append(_issue(ref, "selected_ref_missing"))

        for ref in refs:
            check()
            try:
                read = await file_io(reader.read, ref, MAX_STRM_BYTES)
                digest = _sha256(read.data)
                pointer = None
                if ref in target_refs:
                    try:
                        pointer = parse_video_pointer(read.data, frozen_key, frozen_drives)
                    except CatalogReadError as exc:
                        issues.append(_issue(ref, exc.reason))
                evidence_by_ref[ref] = _LocalEvidence(read, digest, pointer)
                if pointer is not None:
                    groups[(pointer.drive_id, pointer.parent)].append(ref)
            except CatalogReadError as exc:
                issues.append(_issue(ref, exc.reason))

        if len(groups) > MAX_CLOUD_DIRECTORIES:
            raise CatalogReadError("cloud_directory_limit_exceeded")

        total = len(groups)
        if total == 0 and progress is not None:
            await progress(0, 0)
        for visited, group_key in enumerate(sorted(groups), start=1):
            check()
            drive_id, parent = group_key
            directory_observed = datetime.now(timezone.utc)
            files = await list_directory(drive_id, parent)
            listed_directories += 1
            if not isinstance(files, Sequence) or isinstance(files, (str, bytes, bytearray)):
                raise TypeError("invalid_directory_listing")
            if len(files) > MAX_CLOUD_FILES_PER_DIRECTORY:
                raise CatalogReadError("cloud_directory_file_limit_exceeded")
            cloud_files_seen += len(files)
            if cloud_files_seen > MAX_CLOUD_FILES_TOTAL:
                raise CatalogReadError("cloud_file_limit_exceeded")
            for ref in groups[group_key]:
                evidence = evidence_by_ref[ref]
                pointer = evidence.pointer
                if pointer is None:  # pragma: no cover - group membership proves this
                    continue
                source, reason = _matching_source(files, pointer)
                if reason is not None:
                    issues.append(_issue(ref, reason))
                elif source is not None:
                    entries_by_ref[ref] = _entry(ref, evidence, source.size)
                    entry_times_by_ref[ref] = {
                        "observed_at": directory_observed.isoformat(),
                        "expires_at": (directory_observed + EVIDENCE_TTL).isoformat(),
                    }
            if progress is not None:
                await progress(visited, total)

        # Re-read every file that contributed an initial observation, including
        # invalid pointers, so no entry survives a local mutation during I/O.
        for ref in refs:
            check()
            local_evidence = evidence_by_ref.get(ref)
            if local_evidence is None:
                # The first read already made the report incomplete.  A second
                # descriptor-relative read still verifies that every enumerated
                # STRM passed through both pre/post scan checkpoints.
                try:
                    await file_io(reader.read, ref, MAX_STRM_BYTES)
                except CatalogReadError:
                    pass
                continue
            try:
                current = await file_io(reader.read, ref, MAX_STRM_BYTES)
                unchanged = (
                    current.size == local_evidence.read.size
                    and current.mtime_ns == local_evidence.read.mtime_ns
                    and _sha256(current.data) == local_evidence.sha256
                )
            except CatalogReadError:
                unchanged = False
            if not unchanged:
                entries_by_ref.pop(ref, None)
                entry_times_by_ref.pop(ref, None)
                issues.append(_issue(ref, "strm_changed_during_collection"))

        check()
        if not reader.unchanged() or not await file_io(reader.directories_unchanged):
            issues.append(_issue(".", "media_root_changed_during_collection"))

    entries = [entries_by_ref[ref] for ref in sorted(entries_by_ref)]
    scope_complete = not issues and len(entries) == len(target_refs)
    scope = "full" if frozen_selected is None else "selected"
    return {
        "schema": 1,
        "root": str(root.absolute()),
        "observed_at": collection_observed.isoformat(),
        "expires_at": (collection_observed + EVIDENCE_TTL).isoformat(),
        "scope": scope,
        "scope_complete": scope_complete,
        "selected_refs": None if frozen_selected is None else sorted(frozen_selected),
        "complete": scope == "full" and scope_complete,
        "entries": entries,
        "entry_times": {
            ref: entry_times_by_ref[ref] for ref in sorted(entry_times_by_ref)
        },
        "issues": issues,
        "counts": {
            "strm_files": len(refs),
            "selected_strm_files": len(target_refs),
            "verified_pointers": sum(
                evidence.pointer is not None for evidence in evidence_by_ref.values()
            ),
            "cloud_directories": len(groups),
            "listed_directories": listed_directories,
            "cloud_files_seen": cloud_files_seen,
            "entries": len(entries),
            "issues": len(issues),
        },
    }

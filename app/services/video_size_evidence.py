"""Strict, read-only lookup for the active STRM video-size evidence manifest."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.contracts.strm import verify_redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key
from app.services.video_size_publication import (
    SizeGeneration, SizePublicationError, entry_validity, load_size_publication,
)

MAX_ACTIVE_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 100_000
MAX_EVIDENCE_AGE = 30 * 86_400
MAX_INT64 = (1 << 63) - 1


class VideoSizeEvidenceError(ValueError):
    """A stable code that never contains manifest or STRM secrets."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class VideoSizeProof:
    size: int
    source: str
    revision: SizeGeneration | None = None


@dataclass(frozen=True, slots=True)
class _Entry:
    ref: str
    strm_sha256: str
    cloud_identity_digest: str
    strm_size_bytes: int
    video_size_bytes: int
    mtime: int


@dataclass(frozen=True, slots=True)
class _Manifest:
    root: str
    observed_at: float
    expires_at: float
    entries: dict[str, _Entry]
    validity: dict[str, tuple[float, float]]
    revision: SizeGeneration | None = None


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _integer(value: Any, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= MAX_INT64


def _hex_digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _valid_ref(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.lower().endswith(".strm")
        and "\\" not in value
        and all(part not in {"", ".", ".."} for part in value.split("/"))
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _pairs(values: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in values:
        if key in result:
            raise VideoSizeEvidenceError("active_size_evidence_invalid")
        result[key] = value
    return result


def _decode(raw: bytes) -> Any:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_pairs,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
        )
    except VideoSizeEvidenceError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise VideoSizeEvidenceError("active_size_evidence_invalid") from None


def _timestamp(value: Any) -> float:
    if not isinstance(value, str):
        raise ValueError
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc).timestamp()


def _parse_manifest(raw: bytes, revision: SizeGeneration | None = None) -> _Manifest:
    try:
        value = _decode(raw)
        if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value.get("schema") != 1 or value.get("complete") is not True
            or value.get("scope", "full") != "full"):
            raise ValueError
        root = value["root"]
        if (
            not isinstance(root, str)
            or not Path(root).is_absolute()
            or ".." in Path(root).parts
            or "\x00" in root
        ):
            raise ValueError
        if not isinstance(value.get("root_id"), str) or not value["root_id"]:
            raise ValueError
        if not _integer(value.get("binding_version")):
            raise ValueError
        if str(uuid.UUID(value["job_id"])) != value["job_id"]:
            raise ValueError
        account_context = value.get("account_context")
        if (
            not isinstance(account_context, dict)
            or not account_context
            or any(not isinstance(key, str) or not key or not _hex_digest(item)
                   for key, item in account_context.items())
        ):
            raise ValueError
        observed = _timestamp(value["observed_at"])
        expires = _timestamp(value["expires_at"])
        if not 0 < expires - observed <= MAX_EVIDENCE_AGE:
            raise ValueError
        raw_entries = value["entries"]
        if not isinstance(raw_entries, list) or len(raw_entries) > MAX_ENTRIES:
            raise ValueError
        entries: dict[str, _Entry] = {}
        expected_fields = {
            "ref",
            "strm_sha256",
            "cloud_identity_digest",
            "strm_size_bytes",
            "video_size_bytes",
            "mtime",
        }
        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict) or set(raw_entry) != expected_fields:
                raise ValueError
            entry = _Entry(**raw_entry)
            if (
                not _valid_ref(entry.ref)
                or entry.ref in entries
                or not _hex_digest(entry.strm_sha256)
                or not _hex_digest(entry.cloud_identity_digest)
                or not _integer(entry.strm_size_bytes)
                or entry.strm_size_bytes > 65_536
                or not _integer(entry.video_size_bytes)
                or entry.video_size_bytes <= entry.strm_size_bytes
                or not _integer(entry.mtime, 0)
            ):
                raise ValueError
            entries[entry.ref] = entry
        if isinstance(value.get("issues"), list) and value["issues"]:
            raise ValueError
        validity = entry_validity(value, required=revision is not None and revision.generation is not None)
        return _Manifest(root, observed, expires, entries, validity, revision)
    except VideoSizeEvidenceError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError):
        raise VideoSizeEvidenceError("active_size_evidence_invalid") from None


def validate_video_size_report(value: dict) -> None:
    """Validate the evidence projection without activating it or reading media."""
    _parse_manifest(json.dumps(value, allow_nan=False).encode())


def _signed_identity(raw: bytes, key: bytes) -> str:
    try:
        text = raw.decode("utf-8-sig").strip()
        parts = urlsplit(text)
        _ = parts.port
        fields = ("path", "pickcode", "driveId", "sig")
        query = parse_qs(parts.query, keep_blank_values=True)
        if (
            len(text.splitlines()) != 1
            or parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.fragment
            or parts.path != "/redirect"
            or set(query) != set(fields)
            or any(len(query[name]) != 1 for name in fields)
        ):
            raise ValueError
        cloud_path, pickcode, drive_id, signature = (query[name][0] for name in fields)
        if (
            not cloud_path.startswith("/")
            or ".." in PurePosixPath(cloud_path).parts
            or "\x00" in cloud_path
            or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pickcode) is None
            or not drive_id
        ):
            raise ValueError
        if not verify_redirect_signature(cloud_path, pickcode, drive_id, signature, key):
            raise ValueError
        return _sha256((drive_id + "\x00" + pickcode).encode("utf-8"))
    except (UnicodeError, ValueError):
        raise VideoSizeEvidenceError("active_size_binding_changed") from None


class VideoSizeEvidence:
    """Reload and verify active evidence on every lookup; nothing is cached."""

    def __init__(
        self,
        active_path: Path,
        signing_key_path: Path,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.active_path = active_path.absolute()
        self.signing_key_path = signing_key_path.absolute()
        self.clock = clock

    def _active(self) -> _Manifest | None:
        marker = self.active_path.parent.parent / 'video-size-lifecycle-required.json'
        required = False
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            raise VideoSizeEvidenceError('active_size_evidence_invalid') from None
        else:
            try:
                with RootReader(marker.parent) as reader:
                    value = _decode(reader.read(marker.name, 4096).data)
                    if not reader.unchanged():
                        raise ValueError
                if (not isinstance(value, dict) or type(value.get('schema')) is not int
                    or value['schema'] != 1 or value.get('required') is not True):
                    raise ValueError
                required = True
            except (ValueError, OSError):
                raise VideoSizeEvidenceError('active_size_evidence_invalid') from None
        try:
            self.active_path.lstat()
        except FileNotFoundError:
            if required:
                raise VideoSizeEvidenceError('active_size_evidence_pending') from None
            return None
        except OSError:
            raise VideoSizeEvidenceError("active_size_evidence_invalid") from None
        try:
            loaded = load_size_publication(self.active_path, "evidence")
            if required and loaded.revision.generation is None:
                raise VideoSizeEvidenceError('active_size_generation_required')
            raw = json.dumps(loaded.manifest, allow_nan=False).encode()
            if len(raw) > MAX_ACTIVE_BYTES:
                raise CatalogReadError("active_size_evidence_too_large")
            return _parse_manifest(raw, loaded.revision)
        except (CatalogReadError, SizePublicationError, OSError):
            raise VideoSizeEvidenceError("active_size_evidence_invalid") from None

    def lookup(self, root: Path, ref: str, raw: bytes) -> VideoSizeProof:
        """Return the required catalog size or fail closed for a listed entry."""

        if not isinstance(raw, bytes) or not raw or len(raw) > 65_536 or not _valid_ref(ref):
            raise VideoSizeEvidenceError("active_size_evidence_invalid")
        manifest = self._active()
        if manifest is None:
            return VideoSizeProof(len(raw), "strm")
        if manifest.root != str(root.absolute()):
            raise VideoSizeEvidenceError("active_size_root_changed")
        entry = manifest.entries.get(ref)
        if entry is None:
            if manifest.revision is not None and manifest.revision.generation is not None:
                raise VideoSizeEvidenceError("active_size_evidence_pending")
            return VideoSizeProof(len(raw), "strm")
        now = self.clock()
        observed, expires = manifest.validity[ref]
        if not observed - 300 <= now < expires:
            raise VideoSizeEvidenceError("active_size_evidence_expired")
        try:
            with RootReader(root) as reader:
                current = reader.read(ref, 65_536)
                if not reader.unchanged():
                    raise CatalogReadError("media_root_changed")
        except CatalogReadError:
            raise VideoSizeEvidenceError("active_size_file_changed") from None
        if (
            current.data != raw
            or current.size != entry.strm_size_bytes
            or _sha256(current.data) != entry.strm_sha256
            or current.mtime_ns // 1_000_000_000 != entry.mtime
        ):
            raise VideoSizeEvidenceError("active_size_file_changed")
        identity = _signed_identity(current.data, load_signing_key(self.signing_key_path))
        if identity != entry.cloud_identity_digest:
            raise VideoSizeEvidenceError("active_size_binding_changed")
        return VideoSizeProof(entry.video_size_bytes, "active", manifest.revision)

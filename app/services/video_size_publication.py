"""One immutable size-evidence bundle shared by AutoMedia and the NAS relay.

The sole mutable file is a small atomic pointer.  Readers never cache a stale
generation after a failed reload. Readers require the shared directory publication.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from app.services.filesystem_catalog.reader import CatalogReadError, RootReader

MAX_BUNDLE_BYTES = 128 * 1024 * 1024
POINTER_KIND = "video-size-generation-pointer"


class SizePublicationError(ValueError):
    """Stable diagnostics without source URLs or account credentials."""


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def _pairs(values):
    result = {}
    for key, value in values:
        if key in result:
            raise SizePublicationError("size_publication_invalid")
        result[key] = value
    return result


def decode(raw: bytes) -> dict:
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise SizePublicationError("size_publication_invalid") from None


def _generation(value: Any) -> str:
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
        return value
    except ValueError:
        raise SizePublicationError("size_publication_invalid") from None


@dataclass(frozen=True)
class SizeGeneration:
    generation: str | None
    bundle_sha256: str | None
    pointer_sha256: str


@dataclass(frozen=True)
class LoadedSizePublication:
    manifest: dict
    revision: SizeGeneration


def entry_validity(value: dict, *, required: bool = False) -> dict[str, tuple[float, float]]:
    """Read per-file times, or the interval of a newly collected report."""
    try:
        def stamp(raw: Any) -> float:
            if not isinstance(raw, str):
                raise ValueError
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                raise ValueError
            return parsed.astimezone(timezone.utc).timestamp()

        observed, expires = stamp(value["observed_at"]), stamp(value["expires_at"])
        if not 0 < expires - observed <= 30 * 86400:
            raise ValueError
        refs = {entry["ref"] for entry in value["entries"]}
        raw_times = value.get("entry_times")
        if raw_times is None and not required:
            return {ref: (observed, expires) for ref in refs}
        if not isinstance(raw_times, dict) or set(raw_times) != refs:
            raise ValueError
        result = {}
        for ref, raw in raw_times.items():
            if not isinstance(raw, dict) or set(raw) != {"observed_at", "expires_at"}:
                raise ValueError
            start, end = stamp(raw["observed_at"]), stamp(raw["expires_at"])
            if not 0 < end - start <= 30 * 86400 or observed > start or expires > end:
                raise ValueError
            result[ref] = (start, end)
        return result
    except (ValueError, KeyError, TypeError, OverflowError):
        raise SizePublicationError("size_publication_times_invalid") from None


def _pointer(revision: SizeGeneration) -> bytes:
    return encode({"schema": 1, "kind": POINTER_KIND, "generation": revision.generation,
                   "bundle_sha256": revision.bundle_sha256})


@contextmanager
def publication_read_lock(path: Path) -> Iterator[None]:
    """Hold the publisher's inode shared across a complete upstream request.

    The relay needs read-only evidence access. Shared flock works on an O_RDONLY
    descriptor; publishers create this file before enabling pointer mode.
    """
    import fcntl

    try:
        with RootReader(path.absolute().parent) as reader:
            fd = os.open(".publish.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=reader.fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise SizePublicationError("size_publication_lock_invalid")
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SizePublicationError("size_publication_busy") from None
                current = os.stat(".publish.lock", dir_fd=reader.fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino) or not reader.unchanged():
                    raise SizePublicationError("size_publication_lock_invalid")
                yield
            finally:
                os.close(fd)
    except (CatalogReadError, OSError):
        raise SizePublicationError("size_publication_lock_unavailable") from None


def validate_bundle(bundle: dict, generation: str) -> None:
    """Cross-check both projections; domain validators still validate each one."""
    try:
        if (set(bundle) != {"schema", "generation", "evidence", "relay"}
            or type(bundle["schema"]) is not int or bundle["schema"] != 1
            or bundle["generation"] != _generation(generation)):
            raise ValueError
        evidence, relay = bundle["evidence"], bundle["relay"]
        if (not isinstance(evidence, dict) or not isinstance(relay, dict)
            or evidence.get("complete") is not True or evidence.get("issues", [])
            or evidence.get("scope", "full") != "full" or relay.get("enabled") is not True
            or not isinstance(evidence.get("entries"), list)
            or evidence["entries"] != relay.get("entries")
            or evidence.get("entry_times", {}) != relay.get("entry_times", {})
            or any(evidence.get(key) != relay.get(key) for key in ("observed_at", "expires_at"))):
            raise ValueError
        entry_validity(evidence, required=True)
    except (KeyError, TypeError, ValueError):
        raise SizePublicationError("size_publication_projection_mismatch") from None


def load_size_publication(path: Path, kind: Literal["evidence", "relay"]) -> LoadedSizePublication:
    """Read pointer/bundle/pointer through one trusted directory."""
    try:
        with RootReader(path.absolute().parent) as reader:
            raw = reader.read(path.name, MAX_BUNDLE_BYTES).data
            pointer = decode(raw)
            if pointer.get("kind") != POINTER_KIND:
                raise SizePublicationError("size_publication_generation_required")
            if (set(pointer) != {"schema", "kind", "generation", "bundle_sha256"}
                or type(pointer["schema"]) is not int or pointer["schema"] != 1
                or not isinstance(pointer["bundle_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", pointer["bundle_sha256"]) is None):
                raise SizePublicationError("size_publication_invalid")
            generation = _generation(pointer["generation"])
            bundle_raw = reader.read(f"generations/{generation}.json", MAX_BUNDLE_BYTES).data
            if digest(bundle_raw) != pointer["bundle_sha256"]:
                raise SizePublicationError("size_publication_digest_mismatch")
            bundle = decode(bundle_raw)
            validate_bundle(bundle, generation)
            if reader.read(path.name, MAX_BUNDLE_BYTES).data != raw or not reader.unchanged():
                raise SizePublicationError("size_publication_changed")
            return LoadedSizePublication(bundle[kind], SizeGeneration(generation, digest(bundle_raw), digest(raw)))
    except SizePublicationError:
        raise
    except (CatalogReadError, OSError, KeyError, TypeError):
        raise SizePublicationError("size_publication_unavailable") from None


class SizePublicationStore:
    """Prepare immutable candidates then activate with a compare-and-swap pointer.

    The caller owns account/file validation and database publication history.
    ``expected_pointer_sha256`` prevents a resumed or concurrent old publisher from
    replacing a newer active generation.  Abandoned candidates are harmless.
    """

    def __init__(self, active_path: Path):
        self.active_path = active_path.absolute()

    def prepare(self, evidence: dict, relay: dict) -> SizeGeneration:
        generation = str(uuid.uuid4())
        bundle = {"schema": 1, "generation": generation, "evidence": evidence, "relay": relay}
        validate_bundle(bundle, generation)
        raw = encode(bundle)
        if len(raw) > MAX_BUNDLE_BYTES:
            raise SizePublicationError("size_publication_too_large")
        root = self.active_path.parent
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with RootReader(root) as reader:
            try:
                os.mkdir("generations", mode=0o700, dir_fd=reader.fd)
                os.fsync(reader.fd)
            except FileExistsError:
                pass
            fd = os.open("generations", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=reader.fd)
            try:
                filename = generation + ".json"
                file_fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                  0o600, dir_fd=fd)
                with os.fdopen(file_fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(fd)
            finally:
                os.close(fd)
            if not reader.unchanged():
                raise SizePublicationError("size_publication_changed")
        revision = SizeGeneration(generation, digest(raw), "")
        return SizeGeneration(generation, digest(raw), digest(_pointer(revision)))

    def activate(self, candidate: SizeGeneration, expected_pointer_sha256: str | None,
                 *, validate: Callable[[], None]) -> str:
        """Serialize local publishers, validate at commit, and atomically switch."""
        import fcntl

        generation = _generation(candidate.generation)
        pointer = _pointer(candidate)
        if digest(pointer) != candidate.pointer_sha256:
            raise SizePublicationError("size_publication_invalid")
        root = self.active_path.parent
        temporary = ".active-" + uuid.uuid4().hex
        with RootReader(root) as reader:
            lock = os.open(".publish.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                           0o600, dir_fd=reader.fd)
            try:
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise SizePublicationError("size_publication_lock_invalid")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SizePublicationError("size_publication_busy") from None
                raw = reader.read(f"generations/{generation}.json", MAX_BUNDLE_BYTES).data
                if digest(raw) != candidate.bundle_sha256:
                    raise SizePublicationError("size_publication_digest_mismatch")
                validate_bundle(decode(raw), generation)
                try:
                    current = digest(reader.read(self.active_path.name, MAX_BUNDLE_BYTES).data)
                except CatalogReadError:
                    # An absent pointer is distinct from a broken/symlink target.
                    try:
                        os.stat(self.active_path.name, dir_fd=reader.fd, follow_symlinks=False)
                    except FileNotFoundError:
                        current = None
                    else:
                        raise SizePublicationError("size_publication_unavailable") from None
                if current != expected_pointer_sha256:
                    raise SizePublicationError("size_publication_conflict")
                validate()
                if not reader.unchanged():
                    raise SizePublicationError("size_publication_changed")
                # Cooperating publishers hold this lock. Also catch manual edits
                # made while the final domain/file validation was in progress.
                try:
                    checked = digest(reader.read(self.active_path.name, MAX_BUNDLE_BYTES).data)
                except CatalogReadError:
                    try:
                        os.stat(self.active_path.name, dir_fd=reader.fd, follow_symlinks=False)
                    except FileNotFoundError:
                        checked = None
                    else:
                        raise SizePublicationError("size_publication_unavailable") from None
                if checked != current:
                    raise SizePublicationError("size_publication_conflict")
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=reader.fd)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(pointer)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.active_path.name, src_dir_fd=reader.fd, dst_dir_fd=reader.fd)
                os.fsync(reader.fd)
            finally:
                try:
                    os.unlink(temporary, dir_fd=reader.fd)
                except FileNotFoundError:
                    pass
                os.close(lock)
        return digest(pointer)

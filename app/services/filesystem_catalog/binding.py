"""Explicit root registration. Only this administrative step may create a marker."""

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from app.services.filesystem_catalog.reader import CatalogReadError, RootReader


MARKER = ".automedia-root.json"
LEGACY_MARKER = ".mediaauto-root.json"
# Persistent cross-restart identity excludes st_dev because filesystems such as
# Btrfs assign dynamic anonymous device numbers (0:xx) across reboots. In-flight
# TOCTOU checks inside RootReader still compare (st_dev, st_ino).
PERSISTENT_BINDING_FIELDS = ("id", "path", "marker_sha256", "inode")


def _existing_marker(reader: RootReader) -> str | None:
    for name in (MARKER, LEGACY_MARKER):
        try:
            os.stat(name, dir_fd=reader.fd, follow_symlinks=False)
            return name
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CatalogReadError("file_unavailable") from exc
    return None


@dataclass(frozen=True, slots=True)
class RootBinding:
    id: str
    path: str
    marker_sha256: str
    device: int
    inode: int


def inspect_binding(reader: RootReader) -> RootBinding:
    marker_name = _existing_marker(reader) or MARKER
    data = reader.read(marker_name, 4096).data
    try:
        marker = json.loads(data)
        identifier = str(UUID(marker["root_id"]))
        if marker["format"] != 1 or identifier != marker["root_id"]:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise CatalogReadError("root_marker_invalid") from None
    if not reader.unchanged():
        raise CatalogReadError("root_changed")
    return RootBinding(identifier, str(reader.root), hashlib.sha256(data).hexdigest(),
                       reader.initial.st_dev, reader.initial.st_ino)


def register_binding(
    root: Path, *, initialize_marker: bool = False, mount_confirmed: bool = False,
) -> RootBinding:
    """Never create a missing directory or replace an existing marker."""
    if initialize_marker and not mount_confirmed:
        raise CatalogReadError("mount_confirmation_required")
    with RootReader(root) as reader:
        if _existing_marker(reader) is None:
            if not initialize_marker:
                raise CatalogReadError("root_marker_missing") from None
            content = json.dumps({"format": 1, "root_id": str(uuid4())}).encode() + b"\n"
            try:
                fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=reader.fd)
            except FileExistsError:
                pass  # A concurrent registration won; validate its marker below.
            else:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(reader.fd)
        return inspect_binding(reader)


def verify_binding(reader: RootReader, expected: dict) -> None:
    actual = inspect_binding(reader)
    if any(getattr(actual, field) != expected[field]
           for field in PERSISTENT_BINDING_FIELDS):
        raise CatalogReadError("root_binding_changed")

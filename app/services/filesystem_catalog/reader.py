"""Bounded, descriptor-relative reads that never follow directory aliases."""

import os
import errno
import stat
from uuid import uuid4
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator


class CatalogReadError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FileRead:
    data: bytes
    size: int
    mtime_ns: int
    device: int
    inode: int
    ctime_ns: int


class RootReader:
    def __init__(self, root: Path, *, max_entries: int = 100000, max_depth: int = 64,
                 cancel_check: Callable[[], bool] | None = None):
        self.root = root.absolute()
        self.fd = -1
        self.max_entries = max_entries
        self.max_depth = max_depth
        self.cancel_check = cancel_check or (lambda: False)

    def __enter__(self) -> "RootReader":
        try:
            if self.root.resolve(strict=True) != self.root:
                raise CatalogReadError("root_path_unsafe")
            self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise CatalogReadError("root_unavailable") from None
        self.initial = os.fstat(self.fd)
        self.directories: dict[str, tuple[int, ...]] = {}
        return self

    def __exit__(self, *_args) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def unchanged(self) -> bool:
        try:
            current = self.root.stat(follow_symlinks=False)
            return (current.st_dev, current.st_ino) == (self.initial.st_dev, self.initial.st_ino)
        except OSError:
            return False

    def files(self, issues: list[dict[str, str]]) -> list[str]:
        result: list[str] = []
        visited = 0

        def walk(directory: int, parent: PurePosixPath) -> None:
            nonlocal visited
            if self.cancel_check():
                raise CatalogReadError("scan_cancelled")
            if len(parent.parts) > self.max_depth:
                issues.append({"path": str(parent), "reason": "scan_limit_exceeded"})
                return
            try:
                self.directories[str(parent)] = self._directory_token(os.fstat(directory))
                with os.scandir(directory) as entries:
                    names = []
                    for entry in entries:
                        if self.cancel_check():
                            raise CatalogReadError("scan_cancelled")
                        visited += 1
                        if visited > self.max_entries:
                            issues.append({"path": str(parent), "reason": "scan_limit_exceeded"})
                            return
                        names.append(entry.name)
                for name in sorted(names):
                    if visited > self.max_entries:
                        return
                    if self.cancel_check():
                        raise CatalogReadError("scan_cancelled")
                    ref = str(parent / name)
                    try:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            child = os.open(
                                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory,
                            )
                            try:
                                walk(child, parent / name)
                            finally:
                                os.close(child)
                        elif stat.S_ISLNK(info.st_mode):
                            issues.append({"path": ref, "reason": "symlink_not_followed"})
                        elif Path(name).suffix.lower() in {".strm", ".nfo"}:
                            if stat.S_ISREG(info.st_mode):
                                result.append(ref)
                            else:
                                issues.append({"path": ref, "reason": "not_regular_file"})
                    except OSError:
                        issues.append({"path": ref, "reason": "entry_unavailable"})
            except OSError:
                issues.append({"path": str(parent), "reason": "directory_unavailable"})

        walk(self.fd, PurePosixPath())
        return result

    @staticmethod
    def _directory_token(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    def directories_unchanged(self) -> bool:
        """Detect namespace changes, including additions after enumeration.

        This is a conservative check, not a claim of an atomic filesystem snapshot.
        Content writes still require the application's mutation sequence at publish.
        """
        for ref, token in self.directories.items():
            try:
                if ref == ".":
                    current = os.fstat(self.fd)
                else:
                    with self._parent(ref) as (parent, name):
                        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(current.st_mode) or self._directory_token(current) != token:
                    return False
            except (OSError, CatalogReadError):
                return False
        return True

    @contextmanager
    def _parent(self, ref: str) -> Iterator[tuple[int, str]]:
        path = PurePosixPath(ref)
        if path.is_absolute() or ".." in path.parts or not path.name or "\x00" in ref:
            raise CatalogReadError("file_path_unsafe")
        parent = os.dup(self.fd)
        try:
            for name in path.parts[:-1]:
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
                )
                os.close(parent)
                parent = child
            yield parent, path.name
        finally:
            os.close(parent)

    def exists(self, ref: str) -> bool:
        """Distinguish absence from unsafe paths and unavailable directories."""
        try:
            with self._parent(ref) as (parent, name):
                value = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(value.st_mode):
                    raise CatalogReadError("symlink_not_followed")
                if not stat.S_ISREG(value.st_mode):
                    raise CatalogReadError("not_regular_file")
                return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise CatalogReadError("symlink_not_followed") from None
            raise CatalogReadError("file_unavailable") from None

    def file_fingerprint(self, ref: str) -> dict | None:
        """Capture a regular predecessor without loading an artwork into memory."""
        try:
            with self._parent(ref) as (parent, name):
                value = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(value.st_mode):
                    raise CatalogReadError("not_regular_file")
                return {"device": value.st_dev, "inode": value.st_ino, "size": value.st_size,
                        "mtime_ns": value.st_mtime_ns, "ctime_ns": value.st_ctime_ns}
        except FileNotFoundError:
            return None
        except OSError:
            raise CatalogReadError("file_unavailable") from None

    @contextmanager
    def _write_parent(self, ref: str) -> Iterator[tuple[int, str]]:
        path = PurePosixPath(ref)
        if path.is_absolute() or ".." in path.parts or not path.name or "\x00" in ref:
            raise CatalogReadError("file_path_unsafe")
        parent = os.dup(self.fd)
        try:
            for name in path.parts[:-1]:
                try:
                    os.mkdir(name, 0o755, dir_fd=parent)
                    os.fsync(parent)
                except FileExistsError:
                    pass
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = child
            yield parent, path.name
        finally:
            os.close(parent)

    def write_bytes(self, ref: str, payload: bytes, expected: dict | None) -> None:
        """Publish through the bound directory, replacing only its predecessor."""
        def token(parent: int, name: str) -> tuple[int, ...] | None:
            try:
                value = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if not stat.S_ISREG(value.st_mode):
                raise CatalogReadError("not_regular_file")
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

        old = None if expected is None else tuple(expected[k] for k in (
            "device", "inode", "size", "mtime_ns", "ctime_ns"))
        try:
            if not self.unchanged():
                raise CatalogReadError("root_changed")
            with self._write_parent(ref) as (parent, name):
                if token(parent, name) != old:
                    raise CatalogReadError("file_changed_before_write")
                temporary = f".{name}.{uuid4().hex}.tmp"
                try:
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o644, dir_fd=parent)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    if token(parent, name) != old:
                        raise CatalogReadError("file_changed_before_write")
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        pass
        except OSError:
            raise CatalogReadError("file_unavailable") from None

    def read(self, ref: str, limit: int) -> FileRead:
        try:
            with self._parent(ref) as (parent, name):
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode):
                        raise CatalogReadError("not_regular_file")
                    if before.st_size > limit:
                        raise CatalogReadError("file_too_large")
                    data = stream.read(limit + 1)
                    after = os.fstat(stream.fileno())
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                def identity(value: os.stat_result) -> tuple[int, ...]:
                    return (
                        value.st_dev, value.st_ino, value.st_size,
                        value.st_mtime_ns, value.st_ctime_ns,
                    )
                if len(data) > limit:
                    raise CatalogReadError("file_too_large")
                if identity(before) != identity(after) or identity(after) != identity(current):
                    raise CatalogReadError("file_changed_during_read")
                return FileRead(data, after.st_size, after.st_mtime_ns,
                                after.st_dev, after.st_ino, after.st_ctime_ns)
        except OSError:
            raise CatalogReadError("file_unavailable") from None

    def unlink_unchanged(self, ref: str, expected: FileRead) -> None:
        """Remove only the regular file just read, through its bound directory."""
        try:
            if not self.unchanged():
                raise CatalogReadError("root_changed")
            with self._parent(ref) as (parent, name):
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(current.st_mode) or (
                    current.st_dev, current.st_ino, current.st_size,
                    current.st_mtime_ns, current.st_ctime_ns,
                ) != (expected.device, expected.inode, expected.size,
                      expected.mtime_ns, expected.ctime_ns):
                    raise CatalogReadError("file_changed_before_delete")
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
        except OSError:
            raise CatalogReadError("file_unavailable") from None


def load_signing_key(path: Path) -> bytes:
    """Read an existing key. Never import AppPaths or create/rotate a key."""
    with RootReader(path.absolute().parent) as reader:
        key = reader.read(path.name, 4096).data
    if len(key) < 32:
        raise CatalogReadError("invalid_signing_key")
    return key

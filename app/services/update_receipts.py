"""Durable API intent receipts; never execute commands or infer update success."""

from contextlib import closing, contextmanager
import fcntl
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from uuid import UUID, uuid4

from app.update_channel import read_channel_file


class ReceiptStore:
    def __init__(self, requests: Path):
        self.path = requests / '.receipts'

    @contextmanager
    def locked(self):
        if (not self.path.is_absolute() or self.path.parent.is_symlink() or self.path.parent.parent.is_symlink()):
            raise ValueError('invalid_receipt_directory')
        try:
            self.path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            parent = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        if self.path.is_symlink():
            raise ValueError('invalid_receipt_directory')
        fd = os.open(self.path / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('invalid_receipt_lock')
            # Preserve expired request IDs in one compact index. A delayed
            # submission must never become eligible again after file cleanup.
            now = time.time()
            if info.st_size == 0 or now - info.st_mtime > 86400:
                self._retire(now - 2 * 86400)
                os.pwrite(fd, b"1", 0)
            yield
        finally:
            os.close(fd)

    def _index(self):
        path = self.path / ".retired.sqlite"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid_receipt_index")
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS retired(id BLOB PRIMARY KEY, record BLOB NOT NULL) WITHOUT ROWID")
            except BaseException:
                conn.close()
                raise
        finally:
            os.close(fd)
        return conn

    def _retire(self, cutoff: float) -> None:
        expired = []
        for path in self.path.glob("*.json"):
            try:
                identifier = UUID(path.stem)
            except ValueError:
                continue
            if str(identifier) == path.stem and path.lstat().st_mtime < cutoff:
                expired.append(path)
        if not expired:
            return
        with closing(self._index()) as conn, conn:
            conn.executemany("INSERT OR IGNORE INTO retired VALUES(?, ?)", (
                (UUID(path.stem).bytes, read_channel_file(self.path, path.name, 4096)) for path in expired
            ))
        for path in expired:
            path.unlink(missing_ok=True)

    def read(self, request_id: UUID) -> dict | None:
        try:
            raw = read_channel_file(self.path, str(request_id) + '.json', 4096)
        except FileNotFoundError:
            if not (self.path / ".retired.sqlite").exists():
                return None
            with closing(self._index()) as conn:
                row = conn.execute("SELECT record FROM retired WHERE id=?", (request_id.bytes,)).fetchone()
            if row is None:
                return None
            raw = row[0]
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("invalid_receipt")
        return value

    def write(self, request_id: UUID, value: dict):
        temporary = self.path / ('.' + uuid4().hex + '.tmp')
        try:
            with temporary.open('x') as stream:
                os.chmod(temporary, 0o600)
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path / (str(request_id) + '.json'))
            directory = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

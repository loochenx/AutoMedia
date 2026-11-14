"""Durable API intent receipts; never execute commands or infer update success."""

from contextlib import contextmanager
import fcntl
import json
import os
import stat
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
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('invalid_receipt_lock')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def read(self, request_id: UUID) -> dict | None:
        try:
            value = json.loads(read_channel_file(self.path, str(request_id) + '.json', 4096))
            if not isinstance(value, dict):
                raise ValueError('invalid_receipt')
            return value
        except FileNotFoundError:
            return None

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

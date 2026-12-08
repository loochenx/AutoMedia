"""Bounded file transport shared by the web process and external updater.

Keep this module independent of HTTP, credentials and application startup.
"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import time
from uuid import UUID


NAS_MIGRATION_RECEIPT = ".automedia-migration-receipt.json"


def read_channel_file(parent: Path, name: str, limit: int) -> bytes:
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 2:
                for _ in range(5):
                    time.sleep(.005)
                    info = os.fstat(fd)
                    if info.st_nlink != 2:
                        break
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("invalid_update_file")
            data = os.read(fd, limit + 1)
            if len(data) > limit:
                raise ValueError("invalid_update_file")
            return data
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def draining() -> bool:
    return Path("/run/automedia-updates/status/draining").is_file()



def cancel_path(requests: Path, run_id: UUID) -> Path:
    return requests / f"cancel-{run_id}"


@contextmanager
def cutover_lock(requests: Path):
    """Order acceptance of a cancellation against the start of cutover."""
    fd = os.open(requests, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)

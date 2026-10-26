"""Bounded file transport shared by the web process and external updater.

Keep this module independent of HTTP, credentials and application startup.
"""

import os
from pathlib import Path
import stat


def read_channel_file(parent: Path, name: str, limit: int) -> bytes:
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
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

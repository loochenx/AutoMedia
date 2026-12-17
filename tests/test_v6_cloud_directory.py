import asyncio
import sqlite3

import pytest

from app.application.cloud_directory import ensure_bound_directory
from app.db import Database
from app.services.pan115 import CloudFile, Pan115DirectoryError


class Drive:
    instance_id = "drive"

    def __init__(self):
        self.ready = False
        self.writes = 0
        self.parent = "parent"
        self.child = "child"

    async def _get_dir_id(self, path, *, fresh):
        assert fresh
        if path == "/":
            return "0"
        if path == "/target":
            return self.parent
        if self.ready and path == "/target/batch":
            return self.child
        raise FileNotFoundError(path)

    async def list_bound_directory(self, parent, cid, **kwargs):
        assert parent == "/target" and cid == self.parent
        return (
            [CloudFile(self.child, "batch", "/target/batch", 0, True, parent_id=cid)]
            if self.ready
            else []
        )

    async def mkdir(self, cid, name):
        assert cid == self.parent and name == "batch"
        self.writes += 1
        raise TimeoutError("provider may have created it")


def test_lost_mkdir_is_observed_not_repeated_even_after_worker_restart(tmp_path):
    file = tmp_path / "dir.sqlite"
    conn = sqlite3.connect(file)
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    drive = Drive()
    with pytest.raises(TimeoutError):
        asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch"))
    conn.close()
    conn = sqlite3.connect(file)
    conn.row_factory = sqlite3.Row
    with pytest.raises(Pan115DirectoryError, match="未再次创建"):
        asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch"))
    assert drive.writes == 1
    drive.ready = True
    assert asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch")) == "child"
    drive.child = "recreated"
    with pytest.raises(Pan115DirectoryError, match="绑定发生变化"):
        asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch"))
    drive.parent = "another"
    with pytest.raises(Pan115DirectoryError, match="上级绑定变化"):
        asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch"))
    assert drive.writes == 1
    conn.close()

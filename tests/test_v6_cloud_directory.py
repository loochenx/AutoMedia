import asyncio
import sqlite3

import pytest

from app.application.cloud_directory import ensure_bound_directory
from app.db import Database
from app.services.pan115 import CloudFile, Pan115DirectoryError, Pan115DirectoryPendingError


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
    with pytest.raises(Pan115DirectoryPendingError):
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


def test_pan115_client_routes_real_consumer_method_through_the_shared_intent(tmp_path, monkeypatch):
    from app.services.pan115 import Pan115Client

    conn = sqlite3.connect(tmp_path / "shared.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    drive = Drive()
    account = Pan115Client("drive", "mock account", {}, conn=conn)
    monkeypatch.setattr(account, "_get_dir_id", drive._get_dir_id)
    monkeypatch.setattr(account, "list_bound_directory", drive.list_bound_directory)
    monkeypatch.setattr(account, "mkdir", drive.mkdir)
    assert asyncio.run(account.ensure_dir_id("/target")) == "parent"
    with pytest.raises(Pan115DirectoryPendingError):
        asyncio.run(account.ensure_dir_id("/target/batch"))
    with pytest.raises(Pan115DirectoryPendingError):
        asyncio.run(account.ensure_dir_id("/根目录/target/batch"))
    drive.ready = True
    with pytest.raises(Pan115DirectoryError, match="不明确"):
        asyncio.run(account.ensure_dir_id("/target/根目录/batch"))
    assert asyncio.run(account.ensure_dir_id("/target/batch")) == "child"
    assert drive.writes == 1
    conn.close()


def test_organizer_never_falls_back_after_bound_directory_rejects_changed_cid():
    from app.services.organizer import AutoOrganizer

    class Changed:
        async def list_bound_directory(self, path, cid, **kwargs):
            assert path == "/Media/demo" and cid == "original"
            raise Pan115DirectoryError("原转存目录身份已变化")

        async def list(self, *args, **kwargs):
            pytest.fail("不能改用未固定 CID 的目录清单继续整理")

    with pytest.raises(Pan115DirectoryError, match="身份已变化"):
        asyncio.run(AutoOrganizer._target_listing(Changed(), "/Media/demo", "original"))


def test_before_create_fence_blocks_stale_job_without_consuming_a_directory_permit(tmp_path):
    conn = sqlite3.connect(tmp_path / "fence.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    drive = Drive()

    def stale():
        raise ValueError("任务已变化")

    with pytest.raises(ValueError, match="任务已变化"):
        asyncio.run(ensure_bound_directory(conn, drive, "drive", "/target/batch", stale))
    assert drive.writes == 0
    assert not conn.execute("SELECT 1 FROM cloud_directory_intent").fetchone()
    conn.close()

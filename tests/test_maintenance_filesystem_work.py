"""Bounded maintenance and cancellation must leave no detached file writer."""

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from app.config import AppPaths
from app.db import Database
from app.job_center.filesystem_work import filesystem_work
from app.services.filesystem_catalog.reader import CatalogReadError
from app.services.strm import reset_signing_key_cache
from app.services.strm_plan import bounded_strm_files


def test_maintenance_stops_at_entry_limit_and_observes_cancellation(tmp_path):
    for index in range(12):
        (tmp_path / f"{index}.strm").write_text("foreign")
    with pytest.raises(CatalogReadError, match="scan_limit_exceeded"):
        bounded_strm_files(tmp_path, max_entries=3)
    with pytest.raises(CatalogReadError, match="scan_cancelled"):
        bounded_strm_files(tmp_path, cancel_check=lambda: True)


def test_repeated_cancellation_waits_for_file_thread_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "thread.sqlite")
    conn = Database.connect()
    started, finished = threading.Event(), threading.Event()

    def work(own, stop):
        assert own is not conn
        assert own.execute("SELECT 1").fetchone()[0] == 1
        started.set()
        stop.wait(3)
        # Simulate cleanup in a slow filesystem system call.
        threading.Event().wait(.05)
        finished.set()

    async def exercise():
        task = asyncio.create_task(filesystem_work(conn, lambda: None, work))
        while not started.is_set():
            await asyncio.sleep(.001)
        task.cancel()
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    try:
        asyncio.run(exercise())
    finally:
        conn.close()


def test_redirect_reports_missing_signing_key_without_creating_it(tmp_path, monkeypatch):
    from app.main import redirect_app
    monkeypatch.setattr(AppPaths, "STRM_KEY", tmp_path / "missing.key")
    reset_signing_key_cache()
    with TestClient(redirect_app) as client:
        response = client.get("/redirect", params={"path": "/Media/a.mkv", "pickcode": "p", "sig": "invalid"})
    assert response.status_code == 503
    assert response.json()["code"] == "strm_signing_key_unavailable"
    assert not AppPaths.STRM_KEY.exists()

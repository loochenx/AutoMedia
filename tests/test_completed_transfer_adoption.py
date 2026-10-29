"""Existing original files settle by evidence without fabricated deliveries."""

import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.asset_inventory import scan_root
from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.routes.tasks import create_router
from app.services.filesystem_catalog.reader import RootReader
from app.services.filesystem_catalog.scanner import FilesystemScanner
from test_completed_transfer_recovery import recovery as recovery


@pytest.fixture
def indexed(recovery):
    r = recovery
    folder = Path(r.context.local_root) / "电影/测试电影 {tmdb-901}"
    folder.mkdir(parents=True)
    path = folder / "测试电影.strm"
    cloud_path = r.context.cloud_root + "/电影/测试电影.mkv"
    query = {
        "path": cloud_path,
        "pickcode": r.source["pickcode"],
        "driveId": r.context.drive_id,
        "sig": redirect_signature(
            cloud_path, r.source["pickcode"], r.context.drive_id, AppPaths.STRM_KEY.read_bytes()
        ),
    }
    path.write_text(r.context.redirect_base_url + "/redirect?" + urlencode(query))
    nfo = folder / "movie.nfo"
    nfo.write_text("<movie><tmdbid>901</tmdbid></movie>")
    assert (
        scan_root(r.conn, r.context.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())["status"]
        == "published"
    )
    r.path, r.nfo = path, nfo
    r.review = r.engine.transfer_recovery.review(r.task["id"])
    assert r.review.status == "adopt_existing"
    yield r


def adopt(r, **kwargs):
    values = {
        "task_version": r.review.task_version,
        "transfer_version": r.review.transfer_version,
        "asset_id": r.review.local_asset_id,
        "asset_version_id": r.review.local_asset_version_id,
        **kwargs,
    }
    return asyncio.run(
        r.engine.transfer_recovery.local_adoption.adopt(r.task["id"], r.source["id"], **values)
    )


def test_adoption_keeps_original_transfer_and_files_and_is_idempotent(indexed, monkeypatch):
    r = indexed
    monkeypatch.setattr(
        RootReader,
        "files",
        lambda *_: pytest.fail("single-file verification enumerated the directory"),
    )
    transfer = r.engine.store.get_transfer(r.transfer["id"])
    reservation = r.reservations.dump(r.task["delivery_reservation_id"])
    before = {r.path: r.path.read_bytes(), r.nfo: r.nfo.read_bytes()}
    result = adopt(r)
    assert result["state"] == "adopted" and result["delivery_receipt_id"] is None
    assert result["transfer_job_id"] == r.transfer["id"] and result["failure_code"] is None
    receipt = dict(r.conn.execute("SELECT * FROM local_adoption_receipt").fetchone())
    assert receipt["task_id"] == r.task["id"] and receipt["asset_id"] == r.review.local_asset_id
    assert receipt["sha256"] == hashlib.sha256(before[r.path]).hexdigest()
    assert r.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    assert r.engine.store.get_transfer(r.transfer["id"]) == transfer
    assert r.reservations.dump(r.task["delivery_reservation_id"]) == reservation
    assert before == {p: p.read_bytes() for p in before}
    events = r.engine.store.events(r.task["id"])
    assert adopt(r)["state"] == "adopted"
    assert r.engine.store.events(r.task["id"]) == events
    r.client.list.assert_not_called()


@pytest.mark.parametrize(
    "change", ["strm", "nfo", "symlink", "version", "task_version", "original_pickcode"]
)
def test_changes_cannot_be_adopted(indexed, change):
    r = indexed
    kwargs = {}
    if change == "strm":
        r.path.write_text("changed")
    elif change == "nfo":
        r.nfo.write_text("<movie><tmdbid>902</tmdbid></movie>")
    elif change == "symlink":
        original = r.path.with_suffix(".outside")
        original.write_bytes(r.path.read_bytes())
        r.path.unlink()
        r.path.symlink_to(original)
    elif change == "version":
        kwargs["asset_version_id"] = "another-version"
    elif change == "task_version":
        kwargs["task_version"] = "old-task-version"
    else:
        with r.conn:
            source = {**r.source, "pickcode": "another-file"}
            r.conn.execute(
                "UPDATE transfer_job SET discovered_files_json=? WHERE id=?",
                (json.dumps([source]), r.transfer["id"]),
            )
    with pytest.raises(ValueError):
        adopt(r, **kwargs)
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"
    assert not r.conn.execute("SELECT * FROM local_adoption_receipt").fetchall()
    assert not r.conn.execute("SELECT * FROM completed_transfer_recovery").fetchall()
    r.client.list.assert_not_called()


def test_receipt_failure_rolls_back_recovery_event_and_task(indexed):
    r = indexed
    events = r.engine.store.events(r.task["id"])
    with r.conn:
        r.conn.execute(
            "CREATE TRIGGER reject_adoption BEFORE INSERT ON local_adoption_receipt BEGIN SELECT RAISE(ABORT,'adoption-fixture'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="adoption-fixture"):
        adopt(r)
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"
    assert r.engine.store.events(r.task["id"]) == events
    assert not r.conn.execute("SELECT * FROM completed_transfer_recovery").fetchall()


@pytest.mark.parametrize("change", ["root", "task", "manifest", "reservation", "asset"])
def test_version_and_binding_races_do_not_commit(indexed, monkeypatch, change):
    r = indexed
    original = FilesystemScanner.observe_file

    def changed(scanner, *args, **kwargs):
        value = original(scanner, *args, **kwargs)
        # The external modifier owns a separate connection in this file thread.
        conn = sqlite3.connect(AppPaths.DB)
        try:
            with conn:
                if change == "root":
                    conn.execute(
                        "UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?",
                        (r.context.root_id,),
                    )
                elif change == "task":
                    conn.execute(
                        "UPDATE pipeline_task SET state='cancelled' WHERE id=?", (r.task["id"],)
                    )
                elif change == "manifest":
                    conn.execute(
                        "UPDATE transfer_job SET discovered_files_json='[]' WHERE id=?",
                        (r.transfer["id"],),
                    )
                elif change == "reservation":
                    conn.execute(
                        "UPDATE delivery_reservation SET attempt_generation=attempt_generation+1 WHERE id=?",
                        (r.task["delivery_reservation_id"],),
                    )
                else:
                    conn.execute(
                        "UPDATE media_asset SET state='missing' WHERE id=?",
                        (r.review.local_asset_id,),
                    )
        finally:
            conn.close()
        return value

    monkeypatch.setattr(FilesystemScanner, "observe_file", changed)
    with pytest.raises(ValueError):
        adopt(r)
    assert not r.conn.execute("SELECT * FROM local_adoption_receipt").fetchall()


def test_cancellation_drains_file_thread_before_return(indexed, monkeypatch):
    r = indexed
    started, finished = threading.Event(), threading.Event()
    original = FilesystemScanner.observe_file

    def delayed(scanner, *args, **kwargs):
        started.set()
        while not scanner.cancel_check():
            threading.Event().wait(0.002)
        try:
            return original(scanner, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(FilesystemScanner, "observe_file", delayed)

    async def exercise():
        task = asyncio.create_task(
            r.engine.transfer_recovery.local_adoption.adopt(
                r.task["id"],
                r.source["id"],
                task_version=r.review.task_version,
                transfer_version=r.review.transfer_version,
                asset_id=r.review.local_asset_id,
                asset_version_id=r.review.local_asset_version_id,
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(exercise())
    assert not r.conn.execute("SELECT * FROM local_adoption_receipt").fetchall()
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"


def test_http_adoption_uses_reviewed_versions_and_preserves_public_id(indexed):
    r = indexed
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)), prefix="/api/v1")
    with TestClient(app) as client:
        review = client.get(f"/api/v1/tasks/{r.task['id']}/transfer-files").json()["recovery"]
        assert (
            review["status"] == "adopt_existing"
            and review["localAssetId"] == r.review.local_asset_id
        )
        result = client.post(
            f"/api/v1/tasks/{r.task['id']}/adopt-existing",
            json={
                "fileId": review["suggestedFileId"],
                "taskVersion": review["taskVersion"],
                "transferVersion": review["transferVersion"],
                "assetId": review["localAssetId"],
                "assetVersionId": review["localAssetVersionId"],
            },
        )
        assert result.status_code == 200 and result.json()["state"] == "adopted"
        assert result.json()["jobId"] == "media:" + r.task["id"]

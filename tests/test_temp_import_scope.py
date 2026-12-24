"""Offline acceptance of the manual-import confirmation and account fences."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.db import Database
from app.job_center.capabilities import JobExecution
from app.job_center.store import JobStore
from app.repositories import CloudDriveRepo
from app.routes.temp_import import create_router
from app.services.pan115 import Pan115Client
from app.services.temp_import_run import TempImportRun


def _connect(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _run(conn, config, cloud):
    def selected_drive():
        drives = CloudDriveRepo(conn).fetch_all()
        return next(row for row in drives if row["is_default"]), cloud

    jobs = JobStore(conn)
    execution = JobExecution(conn, jobs, lambda _: None,
                             lambda result: {"jobId": result["job"]["id"], "deduplicated": result["deduplicated"]},
                             lambda: config)
    return TempImportRun(SimpleNamespace(execution=execution, temp_drive=selected_drive))


@pytest.fixture
def scope_setup(tmp_path):
    path = tmp_path / "confirmed.sqlite"
    conn = _connect(path)
    Database.run_migrations(conn)
    CloudDriveRepo(conn).add({"id": "one", "name": "test", "kind": "pan115", "configs": {"cookie": "synthetic-secret"}})
    config = SimpleNamespace(tempDir="/TempOld")
    cloud = SimpleNamespace(directory_sample=AsyncMock(return_value={
        "sampleFolders": 1, "sampleFiles": 2, "total": 3001, "partial": True,
    }), list=AsyncMock(side_effect=AssertionError("must not scan")))
    run = _run(conn, config, cloud)
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_jobs=SimpleNamespace(
        temp_import_run=run, temp_import_sources=run.preview_sources))))
    with TestClient(app) as http:
        yield conn, path, config, cloud, run, http
    conn.close()


def _post(http, token, **flags):
    return http.post("/temp-import/runs", json={"scopeToken": token, **flags})


def test_stale_scope_old_failure_and_explicit_new_scan(scope_setup):
    conn, _, config, cloud, run, http = scope_setup
    first = http.get("/temp-import/sources").json()
    assert first["root"] == "/TempOld/人工入库" and first["total"] == 3001 and first["partial"]
    assert "synthetic-secret" not in json.dumps(first) and "folders" not in first
    old = _post(http, first["scopeToken"]).json()["jobId"]
    run.dependencies.execution.jobs.finish(old, "failed", "old")
    config.tempDir = "/TempNew"
    before = tuple(conn.iterdump())
    assert _post(http, first["scopeToken"]).status_code == 409
    assert tuple(conn.iterdump()) == before
    assert cloud.directory_sample.await_count == 1
    new = http.get("/temp-import/sources").json()
    assert new["root"] == "/TempNew/人工入库" and new["startFresh"]
    assert _post(http, new["scopeToken"]).status_code == 409
    assert tuple(conn.iterdump()) == before
    accepted = _post(http, new["scopeToken"], startFresh=True)
    assert accepted.status_code == 202, accepted.text
    new_id = accepted.json()["jobId"]
    assert new_id != old
    assert run.dependencies.execution.jobs.get(old)["state"] == "failed"
    assert dict(conn.execute("SELECT run_id,path FROM temp_import_directory")) == {
        old: "/TempOld/人工入库", new_id: "/TempNew/人工入库"}
    assert cloud.directory_sample.await_count == 2
    cloud.list.assert_not_awaited()


def test_legacy_failed_run_never_infers_account_from_path(scope_setup):
    conn, _, config, cloud, run, http = scope_setup
    first = http.get("/temp-import/sources").json()
    old = _post(http, first["scopeToken"]).json()["jobId"]
    run.dependencies.execution.jobs.finish(old, "failed", "legacy failed")
    with conn:
        conn.execute("UPDATE job_run SET metadata_json=json_remove(metadata_json,'$.sourceScope') WHERE id=?", (old,))
    # A path or old file ID cannot prove that an old transfer used this account.
    current = http.get("/temp-import/sources").json()
    assert current["root"] == first["root"] and current["startFresh"] and not current["resumeExisting"]
    before = tuple(conn.iterdump())
    assert _post(http, current["scopeToken"]).status_code == 409
    assert tuple(conn.iterdump()) == before
    cloud.list.assert_not_awaited()


def test_empty_directory_can_resume_verified_same_scope(scope_setup):
    conn, _, config, cloud, run, http = scope_setup
    old = _post(http, http.get("/temp-import/sources").json()["scopeToken"]).json()["jobId"]
    run.dependencies.execution.jobs.finish(old, "failed", "after planning")
    with conn:
        conn.execute("UPDATE job_run SET metadata_json=json_set(metadata_json,'$.phase','schedule') WHERE id=?", (old,))
    cloud.directory_sample.return_value = {"sampleFolders":0,"sampleFiles":0,"total":0,"partial":False}
    scope = http.get("/temp-import/sources").json()
    assert scope["resumeExisting"] and not scope["startFresh"] and scope["total"] == 0
    assert _post(http, scope["scopeToken"]).json()["jobId"] == old
    assert run.dependencies.execution.jobs.get(old)["state"] == "queued"
    cloud.list.assert_not_awaited()


def test_same_scope_recovery_and_concurrent_repeat_never_enqueue_second_run(scope_setup):
    conn, path, config, cloud, run, http = scope_setup
    scope = http.get("/temp-import/sources").json()
    run_id = _post(http, scope["scopeToken"]).json()["jobId"]
    run.dependencies.execution.jobs.finish(run_id, "failed", "read failed")
    fresh = http.get("/temp-import/sources").json()
    assert not fresh["startFresh"]
    gate = Barrier(2)
    def recover():
        with _connect(path) as other:
            subject = _run(other, config, cloud)
            gate.wait()
            return subject.start(fresh["scopeToken"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(recover) for _ in range(2)]
        assert [future.result(timeout=10)["jobId"] for future in outcomes] == [run_id, run_id]
    assert conn.execute("SELECT count(*) FROM job_run WHERE kind='temp_import_run'").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM job_event WHERE job_id=? AND from_state='failed' AND to_state='queued'", (run_id,)).fetchone()[0] == 1
    cloud.list.assert_not_awaited()


@pytest.mark.parametrize("change", ["credentials", "drive", "path", "inflight"])
def test_scope_account_revision_invalidates_preview_without_queuing(scope_setup, change):
    conn, _, config, cloud, run, http = scope_setup
    preview = http.get("/temp-import/sources").json()
    if change == "inflight":
        async def changed(_):
            config.tempDir = "/TempNew"
            return {"sampleFolders": 1, "sampleFiles": 0, "total": None, "partial": True}
        cloud.directory_sample.side_effect = changed
        assert http.get("/temp-import/sources").status_code == 409
    elif change == "credentials":
        CloudDriveRepo(conn).add({"id":"one","name":"test","kind":"pan115","configs":{"cookie":"synthetic-new-secret"}})
    elif change == "drive":
        CloudDriveRepo(conn).add({"id":"two","name":"test2","kind":"pan115","is_default":True})
    else:
        config.tempDir = "/TempNew"
    before = tuple(conn.iterdump())
    assert _post(http, preview["scopeToken"]).status_code == 409
    assert _post(http, "abc").status_code == 409
    assert _post(http, "123456789.非").status_code == 409
    assert tuple(conn.iterdump()) == before
    assert cloud.directory_sample.await_count == (2 if change == "inflight" else 1)
    cloud.list.assert_not_awaited()
    assert not conn.execute("SELECT 1 FROM job_run WHERE kind='temp_import_run'").fetchone()


def test_client_selection_cannot_cross_account_revision_after_scope_read(scope_setup):
    conn, _, _, cloud, run, _ = scope_setup
    captured = run._scope()
    # Simulate a database writer changing credentials between the local scope
    # read and construction of the client used by the pending apply.
    CloudDriveRepo(conn).add({"id":"one","name":"test","kind":"pan115",
                              "configs":{"cookie":"synthetic-replaced"}})
    with pytest.raises(ValueError, match="入库账号已变化"):
        run.bound_drive(captured)
    cloud.directory_sample.assert_not_awaited()
    cloud.list.assert_not_awaited()


def test_worker_refuses_changed_scope_before_provider_call(scope_setup):
    _, _, config, cloud, run, http = scope_setup
    scope = http.get("/temp-import/sources").json()
    job_id = _post(http, scope["scopeToken"]).json()["jobId"]
    config.tempDir = "/TempNew"
    with pytest.raises(ValueError, match="目录或账号已变化"):
        asyncio.run(run.execute({"id":job_id}))
    cloud.list.assert_not_awaited()


@pytest.mark.parametrize("total", [3001, None])
def test_115_single_page_sample_never_enumerates_followup_pages(total):
    client = Pan115Client.__new__(Pan115Client)
    client._get_dir_id = AsyncMock(return_value="123")
    client._browser_headers = lambda: {}
    rows = [{"cid":str(index + 500), "pid":"123", "n":f"private-name-{index}"} for index in range(1000)]
    response = {"state":True,"data":rows,"cid":"123","offset":0}
    if total is not None:
        response["count"] = total
    client._request = AsyncMock(return_value=httpx.Response(200,json=response))
    sample = asyncio.run(client.directory_sample("/Manual"))
    assert sample == {"sampleFolders":1000,"sampleFiles":0,"total":total,"partial":True}
    client._get_dir_id.assert_awaited_once_with("/Manual",fresh=True)
    client._request.assert_awaited_once()
    assert client._request.await_args.kwargs["params"]["offset"] == "0"
    assert client._request.await_args.kwargs["params"]["limit"] == "1000"
    assert "private-name" not in json.dumps(sample)

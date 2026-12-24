"""Queue/worker integration, cancellation and HTTP safety for shadow scans."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.asset_inventory import catalog_transaction, register_root, scan_root
from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.db import Database
from app.job_center import JobCenter, _JobDeferred
from app.pipeline_store import iso, utcnow
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore


KEY = b"asset-worker-isolated-test-key!!!"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "jobs.sqlite", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    Database.run_migrations(conn)
    root = tmp_path / "media"
    folder = root / "Movie {tmdb-9}"
    folder.mkdir(parents=True)
    sig = redirect_signature("/Media/a.mkv", "pick1", "drive1", KEY)
    (folder / "a.strm").write_text(f"http://nas/redirect?path=/Media/a.mkv&pickcode=pick1&driveId=drive1&sig={sig}")
    key = tmp_path / "key"
    key.write_bytes(KEY)
    monkeypatch.setattr(AppPaths, "STRM_KEY", key)
    center = JobCenter(conn, SimpleNamespace(config=SimpleNamespace(localMediaRoot=str(root), jobRetentionDays=30)), SimpleNamespace())
    yield center, root
    conn.close()


def register(center, root):
    return register_root(center.conn, root, initialize_marker=True, mount_confirmed=True)["id"]


async def wait_until(condition, seconds=4):
    start = time.monotonic()
    while not condition():
        if time.monotonic() - start > seconds:
            raise AssertionError("condition timed out")
        await asyncio.sleep(0.01)


def test_register_job_and_first_scan_use_worker_thread_connection(setup, monkeypatch):
    import app.job_center.asset_jobs as jobs
    center, root = setup
    original = jobs.catalog_connection
    observed_threads = []
    def connect(path):
        observed_threads.append(threading.get_ident())
        conn = original(path)
        assert conn is not center.conn
        return conn
    monkeypatch.setattr(jobs, "catalog_connection", connect)
    first = center.asset_catalog.enqueue_register(str(root))
    assert center.asset_catalog.enqueue_register(str(root))["jobId"] == first["jobId"]
    assert not (root / ".automedia-root.json").exists()
    async def scenario():
        center.start()
        try:
            await wait_until(lambda: center.conn.execute("SELECT 1 FROM asset_root WHERE published_scan_id IS NOT NULL").fetchone())
            await wait_until(lambda: center.store.get(first["jobId"])["state"] == "succeeded")
        finally:
            await center.stop()
    asyncio.run(scenario())
    assert observed_threads and all(value != threading.get_ident() for value in observed_threads)
    root_id = center.conn.execute("SELECT id FROM asset_root").fetchone()[0]
    assert CatalogQuery(center.conn).root(root_id)["counts"] == {"present": 1}
    assert not CatalogQuery(center.conn).root(root_id)["schedule"]["enabled"]
    assert not center.conn.execute("SELECT 1 FROM pipeline_task").fetchone()
    assert {row[0] for row in center.conn.execute("SELECT kind FROM job_run")} == {"asset_root_register", "asset_inventory_scan"}
    related = center.store.relations(first["jobId"])
    assert related[0]["item_type"] == "job_run"


def test_scheduler_only_enqueues_opted_in_roots_and_deduplicates_manual_scan(setup):
    center, root = setup
    root_id = register(center, root)
    assert center.asset_catalog.enqueue_due() == 0
    now = utcnow()
    with center.conn:
        center.conn.execute("INSERT INTO asset_scan_schedule VALUES (?, 1, 900, NULL, ?)", (root_id, iso(now)))
    assert center.asset_catalog.enqueue_due(now) == 1
    job = center.conn.execute("SELECT * FROM job_run").fetchone()
    assert job["source"] == "scheduled" and job["state"] == "queued"
    assert center.asset_catalog.enqueue_scan(root_id)["jobId"] == job["id"]
    assert center.asset_catalog.enqueue_due(now + timedelta(minutes=1)) == 0
    assert center.asset_catalog.enqueue_due(now + timedelta(minutes=16)) == 1
    assert center.conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 1
    assert not center.conn.execute("SELECT 1 FROM asset_scan").fetchone()
    with center.conn:
        center.conn.execute("UPDATE asset_scan_schedule SET enabled = 0")
    assert center.asset_catalog.enqueue_due(now + timedelta(hours=1)) == 0


def test_changed_config_and_binding_are_rejected_before_filesystem_work(setup):
    center, root = setup
    result = center.asset_catalog.enqueue_register(str(root))
    center.pipeline.config.localMediaRoot = str(root / "changed")
    job = center.store.get(result["jobId"])
    with pytest.raises(CatalogStateError, match="configured_root_changed"):
        asyncio.run(center._execute(job))
    assert not (root / ".automedia-root.json").exists()
    root_id = register(center, root)
    result = center.asset_catalog.enqueue_scan(root_id)
    with center.conn:
        center.conn.execute("UPDATE asset_root SET binding_version = binding_version + 1")
    with pytest.raises(CatalogStateError, match="root_binding_changed"):
        asyncio.run(center._execute(center.store.get(result["jobId"])))
    assert not center.conn.execute("SELECT 1 FROM asset_scan").fetchone()


def test_restart_waits_for_old_scan_lease_then_can_recover(setup):
    center, root = setup
    root_id = register(center, root)
    with catalog_transaction(center.conn):
        scan_id = CatalogStore(center.conn).begin(root_id)
    result = center.asset_catalog.enqueue_scan(root_id)
    job = center.store.acquire_for_lane("system")
    with pytest.raises(_JobDeferred):
        asyncio.run(center._execute(job))
    assert center.store.get(result["jobId"])["state"] == "waiting_retry"
    assert center.store.get(result["jobId"])["next_run_at"] == CatalogStore(center.conn).scan(scan_id)["lease_until"]


@pytest.mark.parametrize("shutdown", [False, True])
def test_cancel_and_shutdown_wait_for_thread_and_do_not_publish(setup, monkeypatch, shutdown):
    center, root = setup
    root_id = register(center, root)
    first = scan_root(center.conn, root_id, signing_key=KEY)
    started, ended = threading.Event(), threading.Event()
    original = FilesystemScanner._observe
    def slow_read(self, ref):
        started.set()
        deadline = time.monotonic() + 5
        while not self.cancel_check() and time.monotonic() < deadline:
            time.sleep(0.005)
        try:
            return original(self, ref)
        finally:
            ended.set()
    monkeypatch.setattr(FilesystemScanner, "_observe", slow_read)
    result = center.asset_catalog.enqueue_scan(root_id)
    async def scenario():
        center.start()
        try:
            await wait_until(started.is_set)
            # These polls can execute while the filesystem scan is blocked.
            assert center.store.get(result["jobId"])["state"] == "running"
            if not shutdown:
                center.store.request_cancel(result["jobId"])
                await wait_until(lambda: center.store.get(result["jobId"])["state"] == "cancelled")
        finally:
            await center.stop()
        assert ended.is_set()
    asyncio.run(scenario())
    status = CatalogQuery(center.conn).root(root_id)
    assert status["published_scan_id"] == first["id"]
    assert status["inventory_state"] == "unknown"
    assert center.store.get(result["jobId"])["state"] == ("waiting_retry" if shutdown else "cancelled")


def test_failed_scan_is_a_failed_job_and_does_not_drop_assets(setup):
    center, root = setup
    root_id = register(center, root)
    first = scan_root(center.conn, root_id, signing_key=KEY)
    (root / ".automedia-root.json").unlink()
    result = center.asset_catalog.enqueue_scan(root_id)
    async def scenario():
        center.start()
        try:
            await wait_until(lambda: center.store.get(result["jobId"])["state"] == "failed")
        finally:
            await center.stop()
    asyncio.run(scenario())
    assert CatalogQuery(center.conn).root(root_id)["published_scan_id"] == first["id"]
    assert CatalogQuery(center.conn).root(root_id)["counts"]["present"] == 1
    assert not (root / ".automedia-root.json").exists()


def test_thread_timeout_is_a_real_failure_not_an_infinite_poll(setup):
    center, root = setup
    root_id = register(center, root)
    result = center.asset_catalog.enqueue_scan(root_id)
    def fail(conn, stop):
        raise TimeoutError("simulated filesystem timeout")
    async def scenario():
        with pytest.raises(TimeoutError, match="simulated filesystem timeout"):
            await center.asset_catalog._thread(center.store.get(result["jobId"]), fail)
    asyncio.run(scenario())


def test_asset_mutation_api_requires_csrf_frozen_config_and_only_enqueues(tmp_path, monkeypatch):
    import app.main as main
    from fastapi.testclient import TestClient
    # Previous integration fixtures can bind lazy worker connections to a
    # temporary database. Recreate them for this test's request database.
    asyncio.run(main.services.close())
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "asset-api.sqlite")
    Database.initialize()
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    async def no_redirect():
        return None
    monkeypatch.setattr(main, "run_redirect_server", no_redirect)
    configured = str(tmp_path / "uncreated-media")
    monkeypatch.setattr(main.services.config, "localMediaRoot", configured)
    with TestClient(main.app) as client:
        assert client.post("/api/v1/assets/register", json={}).status_code == 401
        login = client.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"})
        csrf = {"X-CSRF-Token": login.json()["csrfToken"]}
        body = {"configuredPath": configured, "mountConfirmed": True}
        assert client.post("/api/v1/assets/register", json=body).status_code == 403
        assert client.post("/api/v1/assets/register", headers=csrf, json={**body, "configuredPath": "/etc"}).status_code == 409
        assert client.post("/api/v1/assets/register", headers=csrf, json={**body, "mountConfirmed": False}).status_code == 400
        response = client.post("/api/v1/assets/register", headers=csrf, json=body)
        assert response.status_code == 202
        assert not (tmp_path / "uncreated-media").exists()
        assert client.get("/api/v1/assets/overview").json()["activeJobs"][0]["id"] == response.json()["jobId"]
        root = tmp_path / "real-media"
        root.mkdir()
        conn = Database.connect()
        root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]
        conn.close()
        endpoint = f"/api/v1/assets/roots/{root_id}"
        assert client.post(endpoint + "/scan").status_code == 403
        assert client.put(endpoint + "/schedule", json={"enabled": True}).status_code == 403
        result = client.put(endpoint + "/schedule", headers=csrf, json={"enabled": True})
        assert result.status_code == 200 and result.json()["schedule"]["enabled"] == 1
        assert result.json()["automationEnabled"] is False
        result = client.post(endpoint + "/scan", headers=csrf)
        assert result.status_code == 202
        assert client.post(endpoint + "/scan", headers=csrf).json()["jobId"] == result.json()["jobId"]
        assert client.post("/api/v1/assets/roots/unknown/scan", headers=csrf).status_code == 404
        assert client.put("/api/v1/assets/roots/unknown/schedule", headers=csrf, json={"enabled": False}).status_code == 404
        assert client.get(endpoint + "/assets?quarantined=true").json()["total"] == 0
        assert client.get(endpoint + "/assets?state=missing_candidate").status_code == 200
        assert client.get(endpoint + "/assets?state=bad").status_code == 422
        # Scheduler may already have advanced the scan deadline. Same-value
        # retries (including simultaneous HTTP requests) must not touch any row.
        conn = Database.connect()
        try:
            deadline = iso(utcnow() + timedelta(minutes=15))
            original_stamp = iso(utcnow() - timedelta(minutes=3))
            with conn:
                conn.execute("UPDATE asset_scan_schedule SET next_scan_at=?,updated_at=? WHERE root_id=?",
                             (deadline, original_stamp, root_id))
                conn.execute("CREATE TABLE schedule_update_audit (enabled INTEGER)")
                conn.execute("""CREATE TRIGGER audit_schedule_update AFTER UPDATE ON asset_scan_schedule
                    BEGIN INSERT INTO schedule_update_audit VALUES(NEW.enabled); END""")

            def repeat(enabled):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    responses = list(pool.map(lambda _: client.put(endpoint + "/schedule", headers=csrf,
                                                                      json={"enabled": enabled}), range(4)))
                assert all(r.status_code == 200 for r in responses)
                return [r.json()["schedule"] for r in responses]

            def row():
                return tuple(conn.execute("SELECT enabled,interval_seconds,next_scan_at,updated_at FROM asset_scan_schedule"
                                          " WHERE root_id=?", (root_id,)).fetchone())

            assert all(r["nextScanAt"] == deadline for r in repeat(True))
            assert row() == (1, 900, deadline, original_stamp)
            assert not conn.execute("SELECT 1 FROM schedule_update_audit").fetchone()
            assert all(r["nextScanAt"] is None for r in repeat(False))
            disabled = row()
            assert disabled[:3] == (0, 900, None) and disabled[-1] != original_stamp
            repeat(False)
            assert row() == disabled
            assert [r[0] for r in conn.execute("SELECT enabled FROM schedule_update_audit")] == [0]
            started = iso()
            assert all(r["enabled"] == 1 for r in repeat(True))
            enabled = row()
            assert enabled[:2] == (1, 900) and started <= enabled[2] <= iso()
            assert enabled[2] == enabled[3]
            assert [r[0] for r in conn.execute("SELECT enabled FROM schedule_update_audit")] == [0, 1]
        finally:
            conn.close()


def test_v76_schedule_is_additive_and_rollback_safe(setup):
    from app.migrations.v76_asset_scan_schedule import apply
    center, _ = setup
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schema_migration (version TEXT, applied_at TEXT)")
    conn.execute("CREATE TABLE asset_root (id TEXT PRIMARY KEY)")
    conn.execute("BEGIN")
    apply(conn)
    assert conn.in_transaction
    conn.rollback()
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name = 'asset_scan_schedule'").fetchone()
    assert not center.conn.execute("SELECT 1 FROM asset_scan_schedule").fetchone()
    assert not center.conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


def test_v89_indexes_scan_evidence_references(setup):
    center, _ = setup
    indexes = {
        row[0] for row in center.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    assert {
        "asset_version_scan_path",
        "media_asset_first_seen_path",
        "media_asset_last_seen_path",
        "local_adoption_scan_path",
    } <= indexes

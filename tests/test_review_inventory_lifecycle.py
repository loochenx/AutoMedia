"""End-to-end recovery checks for fresh installs and local catalog mutations."""

import asyncio
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.asset_inventory import register_root, scan_root
from app.config import AppPaths
from app.db import Database, StrmOrphanRepo
from app.job_center import JobCenter, _JobDeferred
from app.routes.system import create_router
from app.runtime import AppServices
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.store import CatalogStore
from app.services.local_media import LocalMediaWrites
from app.services.pan115 import CloudFile
from app.services.strm import build_strm_url
from app.services.strm_plan import build_plan
from test_pipeline_engine import engine_for


@pytest.mark.parametrize("existing", ["fresh", "key", "database"])
def test_startup_initializes_only_a_fresh_installation_key(tmp_path, monkeypatch, existing):
    for field, name in {
        "ROOT": ".", "DB": "automedia.sqlite", "CONFIG": "config.json", "SECRETS": "secrets.json",
        "SESSION_KEY": "session.key", "STRM_KEY": "strm-sign.key", "TELEGRAM_SESSION": "telegram-session.enc",
        "LOGS": "logs", "CACHE": "cache", "STRM": "strm", "BACKUP": "backups",
    }.items():
        monkeypatch.setattr(AppPaths, field, tmp_path / name)
    previous = b"existing-private-signing-key-32!!"
    if existing == "key":
        AppPaths.STRM_KEY.write_bytes(previous)
    if existing == "database":
        Database.initialize()
    services = AppServices()
    try:
        if existing == "database":
            assert not AppPaths.STRM_KEY.exists()
        else:
            assert len(AppPaths.STRM_KEY.read_bytes()) >= 32
            assert AppPaths.STRM_KEY.stat().st_mode & 0o777 == 0o600
            if existing == "key":
                assert AppPaths.STRM_KEY.read_bytes() == previous
        media = tmp_path / "media"
        media.mkdir()
        root = register_root(services.job_conn, media, initialize_marker=True, mount_confirmed=True)
        queued = services.jobs.asset_catalog.enqueue_scan(root["id"])
        job = services.jobs.store.get(queued["jobId"])
        if existing == "database":
            with pytest.raises(CatalogReadError, match="file_unavailable"):
                asyncio.run(services.jobs._execute(job))
            assert not AppPaths.STRM_KEY.exists()
        else:
            asyncio.run(services.jobs._execute(job))
            assert CatalogStore(services.job_conn).root(root["id"])["health"] == "healthy"
    finally:
        asyncio.run(services.close())


@pytest.fixture
def library(tmp_path):
    conn, engine = engine_for(tmp_path)
    media = Path(engine.config.localMediaRoot)
    folder = media / "电影" / "Test {tmdb-901}"
    folder.mkdir(parents=True)
    files = []
    for name in ("old", "other"):
        target = folder / (name + ".strm")
        target.write_text(build_strm_url("http://nas:11580", f"/Media/电影/Test {{tmdb-901}}/{name}.mkv",
                                         "pick", "drive", key=AppPaths.STRM_KEY.read_bytes()))
        files.append(target)
    root = dict(conn.execute("SELECT * FROM asset_root").fetchone())
    assert scan_root(conn, root["id"], signing_key=AppPaths.STRM_KEY.read_bytes())["status"] == "published"
    center = JobCenter(conn, engine, SimpleNamespace())
    yield conn, engine, center, root, files
    conn.close()


@pytest.mark.parametrize("paths", [[], ["/incoming/unused.mkv"], ["/Media/nonexistent.mkv"]])
def test_cleanup_without_a_local_mutation_keeps_inventory_current(library, paths):
    conn, engine, _, root, files = library
    before = CatalogStore(conn).root(root["id"])
    LocalMediaWrites(conn, engine.config).remove_replaced(engine.config.localMediaRoot, "/Media", paths)
    assert CatalogStore(conn).root(root["id"]) == before
    assert all(path.exists() for path in files)
    assert engine.snapshots.media_by_tmdb(901, "movie")


@pytest.mark.parametrize("controlled", [True, False])
def test_only_confirmed_local_removal_bypasses_disappearance_protection(library, controlled):
    conn, engine, _, root, files = library
    old = files[0]
    replacement = old.with_name("new.strm")
    replacement.write_bytes(old.read_bytes())
    if controlled:
        cloud = "/Media/" + old.relative_to(engine.config.localMediaRoot).with_suffix(".mkv").as_posix()
        LocalMediaWrites(conn, engine.config).remove_replaced(engine.config.localMediaRoot, "/Media", [cloud])
    else:
        old.unlink()
    result = scan_root(conn, root["id"], signing_key=AppPaths.STRM_KEY.read_bytes())
    if controlled:
        assert result["status"] == "published"
        assert engine.snapshots.media_by_tmdb(901, "movie")
        assert conn.execute("SELECT state FROM media_asset WHERE path=?", (old.relative_to(engine.config.localMediaRoot).as_posix(),)).fetchone()[0] == "missing_confirmed"
    else:
        assert result["status"] == "rejected" and result["reason"] == "mass_disappearance"


@pytest.mark.parametrize("operation", ["rebuild", "generate"])
@pytest.mark.parametrize("failure", [False, True])
def test_strm_maintenance_refreshes_inventory_even_after_partial_failure(library, monkeypatch, operation, failure):
    conn, engine, center, root, files = library
    engine.config.redirectBaseURL = "http://nas:11581"
    entries = [CloudFile(str(index), path.with_suffix(".mkv").name,
                         "/Media/" + path.relative_to(engine.config.localMediaRoot).with_suffix(".mkv").as_posix(),
                         1024, False, pickcode="pick") for index, path in enumerate(files, 1)]
    client = SimpleNamespace(list=AsyncMock(return_value=entries))
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive"}, client))
    if failure:
        original = LocalMediaWrites.write_text
        def write_then_fail(owner, path, text, **kwargs):
            original(owner, path, text, **kwargs)
            raise OSError("write completion interrupted")
        monkeypatch.setattr(LocalMediaWrites, "write_text", write_then_fail)
    queued = center.enqueue_strm_rebuild() if operation == "rebuild" else center.enqueue_strm_generate(mode="apply")
    job = center.store.acquire_for_lane("system")
    assert job["id"] == queued["jobId"]
    if failure:
        with pytest.raises(RuntimeError, match="STRM"):
            asyncio.run(center._execute(job))
    else:
        asyncio.run(center._execute(job))
    center.store.finish(job["id"], "failed" if failure else "succeeded", "finished maintenance")
    assert CatalogStore(conn).root(root["id"])["health"] == "incomplete"
    assert not conn.execute("SELECT 1 FROM asset_scan_schedule WHERE enabled=1").fetchone()
    scan = center.store.acquire_for_lane("system")
    assert scan and scan["kind"] == "asset_inventory_scan"
    asyncio.run(center._execute(scan))
    assert engine.snapshots.media_by_tmdb(901, "movie")


def test_orphan_cleanup_api_queues_inventory_recovery(library):
    conn, engine, center, root, files = library
    preview = build_plan([], target_root="/Media", local_root=Path(engine.config.localMediaRoot),
                         base_url=engine.config.redirectBaseURL, drive_id="drive")
    StrmOrphanRepo(conn).replace_all("preview", preview.orphans)
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(
        db_conn=SimpleNamespace(connection=lambda: conn), config=engine.config, api_jobs=center,
    )))
    with TestClient(app) as client:
        response = client.post("/system/strm/orphans/delete", json={"paths": [str(files[0])]})
    assert response.status_code == 200 and response.json()["deleted"] == 1
    scan = center.store.acquire_for_lane("system")
    assert scan["kind"] == "asset_inventory_scan"
    asyncio.run(center._execute(scan))
    assert CatalogStore(conn).root(root["id"])["health"] == "healthy"


def test_scan_invalidated_after_publication_queues_a_new_scan(library, monkeypatch):
    import app.job_center.asset_jobs as jobs
    conn, engine, center, root, files = library
    original = jobs.scan_root
    def publish_then_mutate(*args, **kwargs):
        result = original(*args, **kwargs)
        LocalMediaWrites(args[0], engine.config).write_text(files[0], files[0].read_text())
        return result
    monkeypatch.setattr(jobs, "scan_root", publish_then_mutate)
    center.asset_catalog.enqueue_scan(root["id"])
    old = center.store.acquire_for_lane("system")
    with pytest.raises(_JobDeferred):
        asyncio.run(center._execute(old))
    next_job = center.store.acquire_for_lane("system")
    assert next_job and next_job["id"] != old["id"] and next_job["kind"] == "asset_inventory_scan"
    monkeypatch.setattr(jobs, "scan_root", original)
    asyncio.run(center._execute(next_job))
    assert engine.snapshots.media_by_tmdb(901, "movie")


def test_tv_context_uses_the_first_air_date_fetched_before_task_creation(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = {"id": "new-show", "title": "新剧", "tmdb_id": 202, "kind": "tv",
                    "season": 1, "enabled": True, "category": "剧集", "start_episode": 1}
    engine.subscription_repo.add(subscription)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(first_air_date="2021-01-01", poster_path=None, expected_episodes={1: 1})),
        season_episodes=AsyncMock(return_value=[{"season": 1, "episode": 1, "aired": True, "air_date": "2021-01-01", "name": "第一集"}]),
    )
    asyncio.run(engine.reconcile_subscription(subscription))
    context = json.loads(conn.execute("SELECT delivery_context_json FROM pipeline_task").fetchone()[0])
    assert json.loads(context["naming_json"])["first_air_date"] == "2021-01-01"
    assert "(2021)" in context["transfer_target_dir"]
    conn.close()


def test_entry_limit_stops_reading_the_directory_iterator(tmp_path, monkeypatch):
    for index in range(20):
        (tmp_path / f"file-{index}.txt").touch()
    original = os.scandir
    observed = []
    @contextmanager
    def bounded(directory):
        with original(directory) as entries:
            def iterator():
                for entry in entries:
                    observed.append(entry.name)
                    yield entry
            yield iterator()
    monkeypatch.setattr(os, "scandir", bounded)
    issues = []
    with RootReader(tmp_path, max_entries=3) as reader:
        assert not reader.files(issues)
    assert len(observed) <= 4
    assert any(issue["reason"] == "scan_limit_exceeded" for issue in issues)


def test_paused_release_probe_can_seed_an_empty_private_history(library, monkeypatch):
    import importlib
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]/'tools'))
    probe=importlib.import_module('nas_release_probe')
    conn=library[0]
    before=conn.execute('SELECT count(*) FROM pipeline_task').fetchone()[0]
    assert before==0
    identifier=probe.pause_sample(conn)
    assert probe.pause_sample(conn)==identifier
    assert conn.execute('SELECT count(*) FROM pipeline_task').fetchone()[0]==1


def test_suite_fixture_is_identified_before_requiring_current_inventory(library,tmp_path,monkeypatch):
    import importlib
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]/'tools'))
    from app.config import AppConfig
    from app.services.library_inventory import LibraryInventory
    fixture=importlib.import_module('drivemby_size_relay_fixture')
    integration=importlib.import_module('suite_integration')
    media=tmp_path/'synthetic';media.mkdir()
    for index in range(4):
        path=media/f'电影/Fixture{index}/video.strm';path.parent.mkdir(parents=True)
        path.write_bytes(fixture.signed_raw(f'/Fixture/{index}.mkv',f'fixture{index}',fixture.MANAGED_DRIVE))
    other=media/'电影/Other/other.strm';other.parent.mkdir();other.write_text('http://127.0.0.1:1/never-played')
    integration.identify_synthetic_media(media)
    conn=library[0];root=register_root(conn,media,initialize_marker=True,mount_confirmed=True)
    assert scan_root(conn,root['id'],signing_key=fixture.KEY)['status']=='published'
    config=AppConfig(localMediaRoot=str(media),inventory={'source':'filesystem','rootId':root['id'],'bindingVersion':root['binding_version']})
    LibraryInventory(conn,lambda:config).require_current()

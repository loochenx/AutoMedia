"""Reproductions for task commands, subscription edits and import concurrency."""

import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.subscription_commands import SubscriptionCommands
from app.contracts.subscriptions import SubscriptionCommand
from app.db import Database, SubscriptionRepo
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore, iso, utcnow
from app.routes.subscriptions import create_router
from app.routes.temp_import import create_router as temp_router
from app.services.temp_import_run import TempImportRun


@pytest.fixture
def conn(tmp_path):
    connection = sqlite3.connect(tmp_path / "review.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(connection)
    yield connection
    connection.close()


def task_with_candidates(conn, state="pending_transfer"):
    sub = (
        SubscriptionCommands(conn)
        .create(SubscriptionCommand(title="作品", tmdb_id=501, kind="movie"))
        .subscription
    )
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 0, 0)
    choices = store.replace_candidates(
        task["id"],
        [
            {"id": "first", "title": "作品", "url": "https://115.com/s/first"},
            {"id": "second", "title": "作品", "url": "https://115.com/s/second"},
        ],
    )
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state=?,selected_candidate_id=? WHERE id=?",
            (state, "first", task["id"]),
        )
        conn.execute("UPDATE resource_candidate SET selected=1 WHERE id='first'")
    return store, task, choices


def test_rejected_selection_does_not_change_candidate_flags(conn):
    store, task, _ = task_with_candidates(conn, "cancelled")
    before = [
        tuple(row) for row in conn.execute("SELECT id,selected FROM resource_candidate ORDER BY id")
    ]
    with pytest.raises(ValueError):
        store.select_candidate(task["id"], "second")
    assert [
        tuple(row) for row in conn.execute("SELECT id,selected FROM resource_candidate ORDER BY id")
    ] == before


@pytest.mark.parametrize("action", ["cancel", "select"])
def test_worker_lease_protects_task_from_manual_commands(conn, action):
    store, task, _ = task_with_candidates(conn)
    store.set_fields(task["id"], lease_until=iso(utcnow() + timedelta(minutes=5)))
    before = store.get_task(task["id"])
    with pytest.raises(ValueError, match="处理"):
        if action == "cancel":
            store.cancel(task["id"])
        else:
            store.select_candidate(task["id"], "second")
    assert store.get_task(task["id"]) == before
    assert (
        conn.execute("SELECT selected FROM resource_candidate WHERE id='first'").fetchone()[0] == 1
    )


def test_waiting_resource_task_can_be_cancelled_as_offered_by_ui(conn):
    store, task, _ = task_with_candidates(conn, "waiting_resource")
    assert store.cancel(task["id"])["state"] == "cancelled"


def subscription_api(conn):
    app = FastAPI()
    app.include_router(
        create_router(SimpleNamespace(db_conn=conn, db_subscription_repo=SubscriptionRepo(conn),
                                      subscription_application=lambda: SubscriptionCommands(conn))),
        prefix="/api/v1",
    )
    return TestClient(app, raise_server_exceptions=False)


def test_conflicting_season_edit_returns_conflict_and_rolls_back_preferences(conn):
    commands = SubscriptionCommands(conn)
    first = commands.create(
        SubscriptionCommand(title="剧集", tmdb_id=502, kind="tv", season=1)
    ).subscription
    commands.create(SubscriptionCommand(title="剧集", tmdb_id=502, kind="tv", season=2))
    before = dict(conn.execute("SELECT * FROM subscription WHERE id=?", (first["id"],)).fetchone())
    with subscription_api(conn) as api:
        response = api.put(
            "/api/v1/subscriptions/" + first["id"], json={"category": "动漫", "season": 2}
        )
    assert response.status_code == 409
    assert (
        dict(conn.execute("SELECT * FROM subscription WHERE id=?", (first["id"],)).fetchone())
        == before
    )


def test_archived_subscription_cannot_be_enabled_by_generic_update(conn):
    commands = SubscriptionCommands(conn)
    sub = commands.create(SubscriptionCommand(title="电影", tmdb_id=503, kind="movie")).subscription
    commands.archive(sub["id"])
    with subscription_api(conn) as api:
        response = api.put("/api/v1/subscriptions/" + sub["id"], json={"enabled": True})
    assert response.status_code == 409
    assert not SubscriptionRepo(conn).fetch_all(True)[0]["enabled"]


def manual_import(conn):
    class Center:
        pass

    center = Center()
    center.conn = conn
    center.store = JobStore(conn)
    center.pipeline = SimpleNamespace(
        tmdb=SimpleNamespace(
            media_details=AsyncMock(
                return_value={
                    "id": 504,
                    "title": "作品",
                    "releaseDate": "2026-01-01",
                }
            )
        )
    )
    center._public = lambda result: {"jobId": result["job"]["id"]}
    run = center.store.enqueue(
        module="system", kind="temp_import_run", title="入库", source="manual"
    )["job"]["id"]
    with conn:
        conn.execute(
            "INSERT INTO temp_import_group(run_id,group_id,folder,query,status) VALUES(?,'group','作品 (2026)','作品','needs_identification')",
            (run,),
        )
        conn.execute(
            "INSERT INTO temp_import_file(run_id,file_id,group_id,source_json) VALUES(?,'file','group','{}')",
            (run,),
        )
    from app.services.temp_import_run import TempImportRunDependencies
    from app.job_center.capabilities import JobExecution
    service = TempImportRun(TempImportRunDependencies(
        execution=JobExecution(conn, center.store, lambda _: None, center._public, lambda: center.pipeline.config),
        tmdb=lambda: center.pipeline.tmdb,
        subscriptions=lambda: center.pipeline.subscription_repo.fetch_all(True),
        category=lambda x: center.pipeline.category(x),
        organize=lambda *a, **k: center.pipeline.organizer.organize_task_file(*a, **k),
        applied_aliases=lambda x: center.pipeline.season_aliases.applied_map(x),
        temp_drive=lambda: center._temp_drive(), temp_claim=lambda *a: center._temp_claim(*a),
        temp_dir_exists=lambda *a: center._temp_dir_exists(*a),
    ))
    file = {
        "fileId": "file",
        "groupId": "group",
        "status": "ready",
        "source": {},
        "plan": {"cloudPath": "/Media/作品.mkv"},
        "recycle": [],
        "sameEpisode": [],
    }
    service._plan_group = AsyncMock(return_value=[file])
    payload = {"revision": 0, "tmdbId": 504, "kind": "movie", "category": "电影"}
    return center, service, run, payload, file


def test_import_rechecks_group_revision_after_network_await(conn):
    center, service, run, payload, file = manual_import(conn)

    async def changed(*_args):
        with conn:
            conn.execute(
                "UPDATE temp_import_group SET revision=1,reason='new decision' WHERE run_id=?",
                (run,),
            )
        return [file]

    service._plan_group = changed
    with pytest.raises(ValueError, match="变化"):
        asyncio.run(service.import_group(run, "group", payload))
    saved = conn.execute(
        "SELECT revision,reason FROM temp_import_group WHERE run_id=?", (run,)
    ).fetchone()
    assert tuple(saved) == (1, "new decision")
    assert (
        conn.execute("SELECT COUNT(*) FROM job_run WHERE kind='temp_import_apply'").fetchone()[0]
        == 0
    )
    assert center.conn is conn


def test_import_queue_failure_cannot_leave_a_saved_plan(conn, monkeypatch):
    center, service, run, payload, _ = manual_import(conn)
    before = [tuple(row) for row in conn.execute("SELECT * FROM temp_import_group")]
    files = [tuple(row) for row in conn.execute("SELECT * FROM temp_import_file")]

    def fail(*_args, **_kwargs):
        raise RuntimeError("queue audit failed")

    monkeypatch.setattr(JobStore, "_event_locked", fail)
    with pytest.raises(RuntimeError, match="queue audit"):
        asyncio.run(service.import_group(run, "group", payload))
    assert [tuple(row) for row in conn.execute("SELECT * FROM temp_import_group")] == before
    assert [tuple(row) for row in conn.execute("SELECT * FROM temp_import_file")] == files
    assert center.conn is conn


@pytest.mark.parametrize(
    "invalid",
    [
        {"revision": []},
        {"tmdbId": []},
        {"tmdbId": 2**63},
        {"targetSeason": -1},
        {"overrides": None},
        {"overrides": [None]},
        {"overrides": [{"fileId": "file", "episode": -1}]},
    ],
)
def test_invalid_manual_import_input_is_rejected_before_network_work(conn, invalid):
    center, service, run, payload, _ = manual_import(conn)
    app = FastAPI()
    app.include_router(
        temp_router(SimpleNamespace(api_jobs=SimpleNamespace(temp_import_run=service))),
        prefix="/api/v1",
    )
    with TestClient(app, raise_server_exceptions=False) as api:
        response = api.post(
            f"/api/v1/temp-import/runs/{run}/groups/group/import", json={**payload, **invalid}
        )
    assert response.status_code == 422
    center.pipeline.tmdb.media_details.assert_not_awaited()


def test_legacy_enabled_archive_remains_protected_from_player_restore(conn):
    from app.application.subscription_commands import SubscriptionConflict
    from app.contracts.moviepilot import parse_moviepilot_subscription

    commands = SubscriptionCommands(conn)
    sub = commands.create(SubscriptionCommand(title="作品", tmdb_id=505, kind="movie")).subscription
    commands.archive(sub["id"])
    with conn:
        conn.execute("UPDATE subscription SET enabled=1 WHERE id=?", (sub["id"],))
    request = parse_moviepilot_subscription(
        {"media_source": "themoviedb", "media_id": "505", "name": "作品", "type": "电影"}
    )
    with pytest.raises(SubscriptionConflict, match="管理端"):
        commands.add_player(request)


@pytest.mark.parametrize("conflict_field", ["recycle", "sameEpisode", "keptExisting"])
def test_manual_import_conflict_preserves_existing_files_and_rejects_confirmation(conn, conflict_field):
    _, service, run, payload, file = manual_import(conn)
    if conflict_field == "keptExisting":
        file["plan"]["keptExisting"] = True
    elif conflict_field == "sameEpisode":
        file["sameEpisode"] = [{"path": "/Media/old.mkv"}]
    else:
        file["recycle"] = ["/Media/old.mkv"]

    preview = asyncio.run(service.import_group(run, "group", payload))
    assert preview["requiresConfirmation"] is True
    assert preview["conflict"]["recycle"] is True
    assert "token" not in preview
    with pytest.raises(ValueError, match="人工入库不替换或回收文件"):
        asyncio.run(service.import_group(run, "group", {**payload, "confirmToken": "legacy-conflict"}))

    assert conn.execute("SELECT revision FROM temp_import_group WHERE run_id=?", (run,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM job_run WHERE kind='temp_import_apply'").fetchone()[0] == 0

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.config import AppConfig, AppPaths
from app.db import CloudDriveRepo, Database, MediaServerRepo, SubscriptionRepo
from app.domain import TaskState
from app.job_center import JobCenter
from app.pipeline_store import iso, utcnow
from app.services.pan115 import CloudFile, Pan115DirectoryResponseError
from app.services.pipeline import PipelineEngine, parse_iso


def engine_for(tmp_path):
    AppPaths.ROOT = tmp_path
    AppPaths.DB = tmp_path / "mediavault.sqlite"
    AppPaths.CONFIG = tmp_path / "config.json"
    AppPaths.SECRETS = tmp_path / "secrets.json"
    AppPaths.SESSION_KEY = tmp_path / ".session-key"
    AppPaths.TELEGRAM_SESSION = tmp_path / "telegram.session.enc"
    AppPaths.LOGS = tmp_path / "logs"
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    config = AppConfig(
        tempDir="/incoming",
        targetDir="/Media",
        localMediaRoot=str(tmp_path / "media"),
        redirectBaseURL="http://127.0.0.1:11580",
        pansouAPIAddress="http://pansou.invalid",
    )
    engine = PipelineEngine(
        conn,
        SubscriptionRepo(conn),
        CloudDriveRepo(conn),
        MediaServerRepo(conn),
        config,
        None,
        SimpleNamespace(send=AsyncMock()),
    )
    return conn, engine


def movie_subscription(identifier="movie-sub"):
    return {
        "id": identifier,
        "title": "测试电影",
        "original_title": "Test Movie",
        "tmdb_id": 901,
        "season": None,
        "kind": "movie",
        "enabled": True,
        "start_episode": 1,
        "category": "电影",
        "aliases": "",
    }


def test_pipeline_movie_full_stage_workflow(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/movie-share",
        source_key="pipeline:movie",
        source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_TRANSFER.value

    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(
        engine,
        "_pansou_check",
        AsyncMock(return_value={
            candidate["url_hash"]: {
                "state": "ok",
                "expires_at": iso(utcnow() + timedelta(hours=1)),
            }
        }),
    )
    discovered = CloudFile(
        "cloud-file",
        "测试电影 2026.mkv",
        "/incoming/测试电影 2026.mkv",
        1024,
        False,
        pickcode="pick",
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(side_effect=[[], [discovered], [discovered], [discovered]]),
        offload=AsyncMock(return_value={"accepted": True}),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    monkeypatch.setattr(
        engine,
        "_drive",
        lambda _drive_id: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.TRANSFERRING.value

    for _ in range(3):
        transfer = engine.store.get_transfer(task["transfer_job_id"])
        engine.store.update_transfer(
            transfer["id"],
            last_checked_at=iso(utcnow() - timedelta(minutes=3)),
        )
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_ORGANIZE.value

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.mkv"
    })
    asyncio.run(engine._organize(task))
    task = engine.store.get_task(task["id"])
    asyncio.run(engine._generate_strm(task))
    task = engine.store.get_task(task["id"])
    strm_path = tmp_path / "media" / "电影" / "测试电影" / "测试电影.strm"
    assert strm_path.exists() and "driveId=drive" in strm_path.read_text()

    engine.snapshots.upsert_mapping({
        "server_id": "server",
        "category": "电影",
        "library_id": "library",
        "library_name": "电影",
        "local_root": str(tmp_path / "media"),
    })
    engine.library_sync.refresh = AsyncMock()
    asyncio.run(engine._request_emby(task))
    task = engine.store.get_task(task["id"])
    engine.snapshots.replace_emby_snapshot(
        "server",
        [{
            "server_id": "server", "library_id": "library",
            "library_name": "电影", "emby_item_id": "emby-movie",
            "tmdb_id": 901, "title": "测试电影", "kind": "movie",
            "category": "电影", "synced_at": iso(),
        }],
        [],
    )
    monkeypatch.setattr(
        engine, "sync_library_and_prewarm", AsyncMock(return_value={"ok": True})
    )
    asyncio.run(engine._confirm_emby(task))
    assert engine.store.get_task(task["id"])["state"] == TaskState.COMPLETED.value
    conn.close()


def test_directory_failure_manual_retry_resumes_only_organize(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("movie-directory-retry")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    engine.store.transition(
        task["id"], TaskState.PENDING_ORGANIZE, "transfer", "测试",
        {"cloud_file_id": "file-1", "cloud_path": "/incoming/raw.mkv"},
    )
    engine.store.fail(
        task["id"], "organize", "directory_response_invalid_retry_exhausted",
        "自动重试已用尽：[directory_response_invalid] 115 目录响应格式异常",
        True, TaskState.PENDING_ORGANIZE,
    )
    retried = engine.store.retry(task["id"])
    assert retried["state"] == TaskState.PENDING_ORGANIZE.value

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.mkv",
    })
    engine._search = AsyncMock()
    engine._submit_transfer = AsyncMock()
    monkeypatch.setattr(
        engine, "_drive", lambda _drive_id: ({"id": "drive"}, SimpleNamespace()),
    )
    asyncio.run(engine.process(retried))
    assert engine.organizer.organize_task_file.await_count == 1
    engine._search.assert_not_awaited()
    engine._submit_transfer.assert_not_awaited()
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_STRM.value

    failure = Pan115DirectoryResponseError()
    assert failure.code == "directory_response_invalid"
    assert "响应格式异常" in str(failure)
    conn.close()


def test_pipeline_reconcile_dispatch_helpers_and_retry(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    movie = movie_subscription("movie-reconcile")
    engine.subscription_repo.add(movie)
    result = asyncio.run(engine.reconcile_subscription(movie))
    assert result["created"] == 1
    # The frequent reconcile path may calculate missing work, but it must not
    # silently turn into a frequent PanSou request.
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == 0

    tv = {
        **movie_subscription("tv-reconcile"),
        "title": "测试剧",
        "tmdb_id": 902,
        "kind": "tv",
        "season": 1,
        "category": "剧集",
    }
    engine.subscription_repo.add(tv)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(expected_episodes={1: 2})),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
            {"season": 1, "episode": 2, "title": "第二集", "air_date": "2026-01-02", "aired": True},
        ]),
    )
    result = asyncio.run(engine.reconcile_subscription(tv))
    assert result["created"] == 2
    all_result = asyncio.run(engine.reconcile_all())
    assert all_result["subscriptions"] == 2

    methods = [
        (TaskState.PENDING_SEARCH, "_search"),
        (TaskState.PENDING_TRANSFER, "_submit_transfer"),
        (TaskState.TRANSFERRING, "_confirm_transfer"),
        (TaskState.PENDING_ORGANIZE, "_organize"),
        (TaskState.PENDING_STRM, "_generate_strm"),
        (TaskState.PENDING_EMBY, "_request_emby"),
        (TaskState.AWAITING_EMBY, "_confirm_emby"),
    ]
    for index, (state, name) in enumerate(methods):
        mocked = AsyncMock()
        monkeypatch.setattr(engine, name, mocked)
        asyncio.run(engine.process({"id": f"dispatch-{index}", "state": state.value}))
        mocked.assert_awaited_once()

    retry_task = engine.store.list_tasks(subscription_id=movie["id"])[0]
    engine._schedule_search_retry(retry_task, "无资源", network_error=True)
    updated = engine.store.get_task(retry_task["id"])
    assert updated["attempt_count"] == 1
    transition = Mock()
    monkeypatch.setattr(engine.store, "transition", transition)
    engine._schedule_business_retry(
        {**updated, "state": TaskState.PENDING_TRANSFER.value},
        "临时错误",
    )
    transition.assert_called_once()
    assert engine._stage(TaskState.ORGANIZING.value) == "organize"
    assert engine._resume_state(TaskState.GENERATING_STRM.value) == TaskState.PENDING_STRM
    assert engine._titles(tv) == ["测试剧", "Test Movie"]
    assert engine._category({"kind": "tv"}) == "剧集"
    assert parse_iso("bad") is None and parse_iso(None) is None
    assert parse_iso("2026-01-01T00:00:00") is not None


def test_automatic_prewarm_only_queries_when_structured_catalog_has_a_gap(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("conditional-prewarm")
    engine.subscription_repo.add(subscription)
    asyncio.run(engine.reconcile_subscription(subscription))

    queued = engine.prewarm_subscription(
        subscription, priority=80, reason="subscription_initial", force=False,
    )
    assert queued == 2  # title + original title, each one real provider request
    before = conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0]

    engine.resources.ingest(
        "telegram", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/conditional-resource",
        source_key="conditional-resource", source_name="频道",
    )
    assert engine.resources.classify_for_subscription(subscription) == 1
    assert engine.prewarm_subscription(
        subscription, priority=80, reason="subscription_initial", force=False,
    ) == 0
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == before
    conn.close()


def test_new_structured_resource_refreshes_stale_manual_candidates_locally(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = {
        "id": "manual-candidate-refresh", "title": "将夜", "original_title": "将夜",
        "tmdb_id": 282136, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "剧集", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    for suffix in ("old-a", "old-b"):
        engine.resources.ingest(
            "telegram", f"将夜 S01E06 {suffix}", f"https://115.com/s/{suffix}",
            source_key=f"tg:{suffix}", source_name="旧候选",
        )
    engine.resources.classify_for_subscription(subscription)
    task, _ = engine.store.create_task(subscription, 1, 6)
    asyncio.run(engine._search(task))
    assert engine.store.get_task(task["id"])["state"] == TaskState.AWAITING_SELECTION.value
    assert len(engine.store.candidates(task["id"])) == 2

    resource_id, _ = engine.resources.ingest(
        "pansou", "电视剧：将夜 (2026) - S01E06", "https://115.com/s/new-candidate",
        source_key="pansou:new-candidate", source_name="tg:gimy115",
    )
    result = engine.classify_collected_resources("将夜")
    refreshed = engine.store.candidates(task["id"])

    assert result["refreshed"] == 1
    assert {item["resource_id"] for item in refreshed} >= {resource_id}
    assert len(refreshed) == 3
    event_count = len(engine.store.events(task["id"]))
    unchanged = engine.refresh_task_candidates(task["id"])
    assert unchanged["changed"] is False
    assert len(engine.store.events(task["id"])) == event_count
    conn.close()


def test_periodic_resource_refresh_has_twenty_outbound_query_budget(tmp_path):
    conn, engine = engine_for(tmp_path)
    for index in range(15):
        subscription = {
            **movie_subscription(f"refresh-{index}"),
            "title": f"刷新电影 {index}", "original_title": f"Refresh Movie {index}",
            "tmdb_id": 10000 + index,
        }
        engine.subscription_repo.add(subscription)
        asyncio.run(engine.reconcile_subscription(subscription))

    async def finish_one_fetch():
        pending = engine.resources.acquire_fetch()
        if pending:
            engine.resources.finish_fetch(pending, "success", 0)

    engine._process_resource_fetch = finish_one_fetch
    center = JobCenter(conn, engine, SimpleNamespace())
    job_id = center.enqueue_resource_refresh("manual")["jobId"]
    job = center.store.acquire()
    assert job and job["id"] == job_id
    asyncio.run(center._execute(job))

    assert conn.execute(
        "SELECT COUNT(*) FROM resource_fetch_job WHERE provider = 'pansou'"
    ).fetchone()[0] == 20
    skipped = conn.execute(
        "SELECT COUNT(*) FROM subscription_resource_refresh WHERE last_skip_reason = 'capacity'"
    ).fetchone()[0]
    assert skipped == 5
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0
    conn.close()


def test_pipeline_waits_for_structured_catalog_instead_of_live_source_search(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("catalog-only")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    asyncio.run(engine._search(task))

    current = engine.store.get_task(task["id"])
    assert current["state"] == TaskState.WAITING_RESOURCE.value
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == 0
    conn.close()
    conn.close()

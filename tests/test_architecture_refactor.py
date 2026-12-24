import asyncio
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import (
    AppConfig,
    AppPaths,
    CredentialStore,
    save_config_and_secrets,
)
from app.domain import TaskState
from app.log_buffer import LogBufferHandler, log_buffer_handler
from app.runtime import AppServices


@pytest.fixture(autouse=True)
def fresh_runtime():
    # Other integration fixtures temporarily switch AppPaths.  The lazy
    # runtime must bind to this test's current database, not an earlier one.
    asyncio.run(main.services.close())
    yield
    asyncio.run(main.services.close())


def authenticated_client(monkeypatch):
    monkeypatch.setattr(AppServices, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    client = TestClient(main.app)
    client.__enter__()
    import tempfile
    from pathlib import Path
    from current_pipeline import configure_delivery
    engine = main.services.pipeline
    engine.config.localMediaRoot = str(Path(tempfile.mkdtemp(prefix="automedia-architecture-")).resolve() / "media")
    engine.config.tempDir = "/incoming"
    engine.config.targetDir = "/Media"
    engine.config.redirectBaseURL = "https://media.example.test"
    from app.config import AppPaths
    original_key = AppPaths.STRM_KEY
    configure_delivery(engine, Path(engine.config.localMediaRoot).parent)
    original_key.parent.mkdir(parents=True, exist_ok=True)
    original_key.write_bytes(AppPaths.STRM_KEY.read_bytes())
    AppPaths.STRM_KEY = original_key
    engine.config.save()
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "automedia", "password": "correct-horse-battery-staple"},
    )
    return client, login.json()["csrfToken"]


def test_bootstrap_callback_uses_current_runtime_after_restart(monkeypatch):
    from app.runtime import ServiceProxy

    async def scenario():
        service = ServiceProxy()
        first = service.initialize()
        start = service.bootstrap
        await service.close()
        second = service.initialize()
        try:
            assert second is not first
            boot = AsyncMock()
            monkeypatch.setattr(second, "bootstrap", boot)
            await start()
            boot.assert_awaited_once_with()
        finally:
            await service.close()

    asyncio.run(scenario())


def test_runtime_owners_use_distinct_sqlite_connections():
    owners = [
        main.services.db_conn,
        main.services.pipeline_conn,
        main.services.telegram_conn,
        main.services.job_conn,
        main.services.bot_conn,
    ]
    assert len({id(connection) for connection in owners}) == len(owners)
    for connection in owners:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_read_model_and_recovery_migrations_are_present():
    versions = {
        row["version"]
        for row in main.services.db_conn.execute(
            "SELECT version FROM schema_migration"
        ).fetchall()
    }
    assert {
        "v16_subscription_archive", "v17_read_model_indexes",
        "v22_telegram_index_diagnostics", "v32_telegram_sync_recovery",
        "v33_resource_origin_coverage",
        "v34_resource_title_cleanup",
        "v35_resource_episode_markers",
        "v36_resource_url_episode_guard", "v37_access_code_review_state",
        "v38_offline_transfer_type", "v39_unified_resource_types",
    } <= versions
    columns = {
        row["name"]
        for row in main.services.db_conn.execute(
            "PRAGMA table_info(subscription)"
        ).fetchall()
    }
    assert "archived_at" in columns
    telegram_columns = {
        row["name"]
        for row in main.services.db_conn.execute(
            "PRAGMA table_info(telegram_channel)"
        ).fetchall()
    }
    assert {
        "consecutive_failures", "next_retry_at", "last_attempt_at",
        "last_success_at", "last_failure_code",
    } <= telegram_columns
    origin_columns = {
        row["name"] for row in main.services.db_conn.execute(
            "PRAGMA table_info(resource_origin)"
        ).fetchall()
    }
    assert "access_code_state" in origin_columns
    assert {
        row["name"]
        for row in main.services.db_conn.execute(
            "PRAGMA table_info(resource_origin_coverage)"
        ).fetchall()
    } >= {"origin_id", "season", "episode", "coverage_kind"}


def test_subscription_archive_preserves_history_and_can_restore(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    subscription = {
        "id": f"archive-{uuid.uuid4()}",
        "title": "归档历史测试",
        "tmdb_id": int(uuid.uuid4().int % 1_000_000_000),
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "剧集",
    }
    main.services.db_subscription_repo.add(subscription)
    waiting, _ = main.services.pipeline.store.create_task(subscription, 1, 1)
    active, _ = main.services.pipeline.store.create_task(subscription, 1, 2)
    main.services.pipeline.store.transition(
        active["id"], TaskState.SEARCHING, "search", "进入执行阶段"
    )
    main.services.pipeline.store.transition(
        active["id"], TaskState.PENDING_TRANSFER, "transfer", "已进入写入阶段"
    )
    before_events = len(main.services.pipeline.store.events(active["id"]))
    try:
        archived = client.delete(
            f"/api/v1/subscriptions/{subscription['id']}",
            headers={"X-CSRF-Token": csrf},
        )
        assert archived.status_code == 200
        assert archived.json()["status"] == "archived"
        assert main.services.pipeline.store.get_task(waiting["id"])["state"] == "cancelled"
        assert main.services.pipeline.store.get_task(active["id"])["state"] == "pending_transfer"
        assert len(main.services.pipeline.store.events(active["id"])) == before_events
        assert all(
            item["id"] != subscription["id"]
            for item in client.get("/api/v1/subscriptions").json()
        )
        archived_items = client.get(
            "/api/v1/subscriptions?includeArchived=true"
        ).json()
        assert any(
            item["id"] == subscription["id"] and item["archivedAt"]
            for item in archived_items
        )
        restored = client.post(
            f"/api/v1/subscriptions/{subscription['id']}/restore",
            headers={"X-CSRF-Token": csrf},
        )
        assert restored.status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_settings_patch_is_partial_and_validation_is_all_or_nothing(monkeypatch):
    # See test_api_auth: patching the ServiceProxy leaks past the test.
    monkeypatch.setattr(
        AppServices,
        "reload_config",
        lambda self: setattr(self, "config", AppConfig.load()),
    )
    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    try:
        original = client.get("/api/v1/settings").json()
        changed = client.patch(
            "/api/v1/settings",
            headers=headers,
            json={"targetDir": "/transactional-target"},
        )
        assert changed.status_code == 200
        current = client.get("/api/v1/settings").json()
        assert current["targetDir"] == "/transactional-target"
        assert current["tempDir"] == original["tempDir"]
        assert current["strReplaceRules"] == original["strReplaceRules"]

        rejected = client.patch(
            "/api/v1/settings",
            headers=headers,
            json={
                "targetDir": "/must-not-persist",
                "telegramAPIId": "invalid",
                "telegramAPIHash": "short",
            },
        )
        assert rejected.status_code == 400
        assert (
            client.get("/api/v1/settings").json()["targetDir"]
            == "/transactional-target"
        )
    finally:
        client.__exit__(None, None, None)


def test_settings_file_publish_failure_restores_both_documents(monkeypatch):
    config = AppConfig.load()
    config.save()
    CredentialStore.save({"rollback.secret": "before"})
    config_before = AppPaths.CONFIG.read_bytes()
    secrets_before = AppPaths.SECRETS.read_bytes()
    real_replace = __import__("os").replace
    failed = False

    def fail_second_publish(source, target):
        nonlocal failed
        if not failed and str(target) == str(AppPaths.SECRETS):
            failed = True
            raise OSError("simulated publish failure")
        return real_replace(source, target)

    monkeypatch.setattr("app.config.os.replace", fail_second_publish)
    target = AppConfig.load()
    target.targetDir = "/should-rollback"
    try:
        save_config_and_secrets(target, {"rollback.secret": "after"})
    except OSError:
        pass
    else:
        raise AssertionError("预期设置发布失败")
    assert AppPaths.CONFIG.read_bytes() == config_before
    assert AppPaths.SECRETS.read_bytes() == secrets_before


def test_log_buffer_resize_keeps_the_newest_entries_and_follows_config(monkeypatch):
    handler = LogBufferHandler(maxlen=3)
    for index in range(3):
        handler.buffer.append({"message": str(index)})

    # 调小时从最旧的一头丢——正好是 deque 自己的语义，不用另写取舍。
    handler.resize(2)
    assert [item["message"] for item in handler.buffer] == ["1", "2"]
    assert handler.buffer.maxlen == 2
    # 0 在保留期里表示「永久」，但条数没有这个含义，当成非法值忽略。
    handler.resize(0)
    assert handler.buffer.maxlen == 2
    handler.resize(5)
    assert [item["message"] for item in handler.buffer] == ["1", "2"]

    # 改完设置要当场生效，不能等到下次重启——重启本来就会把缓冲清空。
    monkeypatch.setattr(
        "app.runtime.AppConfig.load", lambda: AppConfig(logBufferSize=500)
    )
    main.services.reload_config()
    assert log_buffer_handler.buffer.maxlen == 500
    monkeypatch.undo()
    main.services.reload_config()
    assert log_buffer_handler.buffer.maxlen == 2000




def test_tmdb_proxy_toggle_decides_whether_the_client_gets_the_proxy(monkeypatch):
    # api.tmdb.org answers directly, so routing TMDB through the shared HTTP
    # proxy is a choice — and while it is on, a sleeping proxy machine takes
    # metadata down with it.  The toggle has to reach the client, not just the
    # config file.
    for use_proxy, expected in ((True, "http://192.168.0.12:6152"), (False, None)):
        services = AppServices.__new__(AppServices)
        services.config = AppConfig(
            httpProxy="http://192.168.0.12:6152",
            tmdbUseProxy=use_proxy,
        )
        services.http_proxy = services.config.httpProxy
        monkeypatch.setattr(
            "app.runtime.CredentialStore.get", lambda key: "tmdb-key"
        )
        assert services._make_tmdb().proxy == expected


def test_tmdb_proxy_preference_survives_a_config_round_trip(tmp_path, monkeypatch):
    import json

    from app.config import AppConfig, AppPaths

    path = tmp_path / "config.json"
    monkeypatch.setattr(AppPaths, "CONFIG", path)
    monkeypatch.setattr("app.config.CredentialStore.get", lambda key: None)

    # An install that predates the toggle keeps reaching TMDB through the proxy.
    path.write_text(json.dumps({"httpProxy": "http://proxy:1080"}), encoding="utf-8")
    assert AppConfig.load().tmdbUseProxy is True

    path.write_text(
        json.dumps({**AppConfig(tmdbUseProxy=False).to_dict()}), encoding="utf-8"
    )
    assert AppConfig.load().tmdbUseProxy is False




def test_unavailable_local_inventory_api_returns_503_without_legacy_fallback(monkeypatch):
    client, _ = authenticated_client(monkeypatch)
    monkeypatch.setattr(main.services.config, 'inventory', {'source':'filesystem','rootId':'missing','bindingVersion':1})
    try:
        response = client.get('/api/v1/library')
        assert response.status_code == 503
        assert response.json()['code'] == 'inventory_binding_unavailable'
    finally:
        client.__exit__(None,None,None)


def test_http_job_commands_temp_import_and_projection_use_each_request_connection(monkeypatch):
    """Exercise real middleware binding; worker/fallback SQL is forbidden."""
    import sqlite3

    from app.db import Database

    client, csrf = authenticated_client(monkeypatch)
    runtime = main.services.initialize()
    headers = {"X-CSRF-Token": csrf}
    failed = runtime.jobs.store.enqueue(
        module="sync", kind="presentation_observe", title="request boundary",
        source="test", target_type="presentation_observation", target_id="missing-observation",
        metadata={"observationId": "missing-observation"},
    )["job"]
    runtime.jobs.store.finish(failed["id"], "failed", "旧版展示识别失败", failure_code="http_429")
    owner_sql = []
    owners = [runtime.api_fallback_conn, runtime.pipeline_conn, runtime.job_conn,
              runtime.scheduler_conn, runtime.telegram_conn, runtime.bot_conn]
    for owner in owners:
        owner.set_trace_callback(owner_sql.append)
    original_connect = Database.connect.__func__
    requests = []

    def observed_connect(cls):
        connection = original_connect(cls)
        statements = []
        connection.set_trace_callback(statements.append)
        requests.append((connection, statements))
        return connection

    monkeypatch.setattr(Database, "connect", classmethod(observed_connect))
    try:
        assert client.get("/healthz").is_success
        assert client.get("/api/v1/auth/session").is_success
        assert requests == []
        rebuilt = client.post("/api/v1/system/strm/rebuild", headers=headers)
        assert rebuilt.status_code == 202, rebuilt.text
        monkeypatch.setattr("app.services.pan115.Pan115GuardRegistry.get", lambda *_args, **_kwargs: object())
        monkeypatch.setattr("app.services.temp_import.TempPan115Client.directory_sample", AsyncMock(return_value={
            "sampleFolders": 1, "sampleFiles": 0, "total": 1, "partial": False,
        }))
        scope = client.get("/api/v1/temp-import/sources")
        assert scope.status_code == 200, scope.text
        started = client.post("/api/v1/temp-import/runs", headers=headers, json={"scopeToken": scope.json()["scopeToken"]})
        assert started.status_code == 202, started.text
        latest = client.get("/api/v1/temp-import/runs/latest")
        assert latest.status_code == 200
        assert latest.json()["runId"] == started.json()["jobId"]
        summary = client.get("/api/v1/jobs/summary")
        assert summary.status_code == 200
        retried = client.post(f"/api/v1/jobs/job:{failed['id']}/retry", headers=headers)
        assert retried.status_code == 409
        assert retried.json()["detail"] == "展示识别功能已停用"
        assert len(requests) == 6
        assert len({id(connection) for connection, _ in requests}) == 6
        assert not owner_sql
        assert any("INSERT INTO job_run" in sql for sql in requests[0][1])
        assert any("cloud_drive_instance" in sql and "SELECT" in sql for sql in requests[1][1])
        assert not any("INSERT INTO job_run" in sql for sql in requests[1][1])
        assert any("INSERT OR IGNORE INTO temp_import_directory" in sql for sql in requests[2][1])
        assert any("temp_import_directory" in sql and "SELECT" in sql for sql in requests[3][1])
        assert any("FROM job_run" in sql for sql in requests[4][1])
        assert any("FROM job_run" in sql for sql in requests[5][1])
        assert not any("UPDATE job_run" in sql for sql in requests[5][1])
        for connection, _ in requests:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                connection.execute("SELECT 1")
    finally:
        for owner in owners:
            owner.set_trace_callback(None)
        client.__exit__(None, None, None)


def test_runtime_request_views_never_start_extra_workers_or_schedulers(monkeypatch):
    from app.services.runtime_scheduler import RuntimeScheduler

    runtime = main.services.initialize()
    assert runtime.pipeline_enqueue.conn is runtime.pipeline_conn
    assert runtime.pipeline_enqueue.pipeline is runtime.pipeline
    assert runtime.pipeline.job_center.enqueue_metadata_scrape.__self__ is runtime.pipeline_enqueue
    assert runtime.job_pipeline.job_center.enqueue_metadata_scrape.__self__ is runtime.jobs
    assert runtime.api_jobs.conn is runtime.db_conn
    assert runtime.api_jobs.pipeline is runtime.api_pipeline
    assert runtime.api_jobs.temp_import_run.conn is runtime.db_conn
    assert runtime.api_jobs.telegram.conn is runtime.db_conn
    assert runtime.job_commands.conn is runtime.db_conn
    assert runtime.job_read_model.tasks is runtime.api_pipeline.store
    assert runtime.telegram_bot.jobs.tasks.conn is runtime.bot_conn
    assert runtime.jobs.recover_sync_jobs == runtime.telegram_source.recover_sync_jobs
    assert runtime.jobs.recover_index_channels == runtime.telegram_source.recover_recent_index_channels
    assert runtime.api_pipeline.job_center.enqueue_metadata_scrape.__self__ is runtime.api_jobs
    assert runtime.api_pipeline.job_center.enqueue_share_scan.__self__ is runtime.api_jobs
    assert runtime.api_pipeline.job_center.enqueue_episode_metadata.__self__ is runtime.api_jobs
    assert RuntimeScheduler.INTERVAL_SECONDS == 30
    monkeypatch.setenv("AUTOMEDIA_DISABLE_WORKER", "false")
    monkeypatch.setattr(runtime.telegram_source, "restore", AsyncMock())
    started = []
    for label, owner in (
        ("pipeline", runtime.pipeline), ("jobs", runtime.jobs),
        ("telegram_bot", runtime.telegram_bot), ("scheduler", runtime.scheduler),
        ("api_jobs", runtime.api_jobs), ("scheduler_jobs", runtime.scheduler_jobs),
        ("pipeline_enqueue", runtime.pipeline_enqueue),
        ("api_pipeline", runtime.api_pipeline), ("job_pipeline", runtime.job_pipeline),
        ("scheduler_pipeline", runtime.scheduler_pipeline),
    ):
        monkeypatch.setattr(owner, "start", lambda label=label: started.append(label))
    asyncio.run(runtime.bootstrap())
    assert started == ["pipeline", "jobs", "telegram_bot", "scheduler"]
    assert runtime.api_jobs.worker_tasks == {}
    assert runtime.scheduler_jobs.worker_tasks == {}
    assert runtime.pipeline_enqueue.worker_tasks == {}


def test_pipeline_enqueue_callbacks_share_owner_and_roll_back_with_task(monkeypatch):
    client, _ = authenticated_client(monkeypatch)
    runtime = main.services.initialize()
    conn = runtime.pipeline_conn
    identifier = f"owner-{uuid.uuid4().hex}"
    subscription = {"id": identifier, "tmdb_id": 991122, "title": "owner transaction",
                    "kind": "movie", "enabled": True}
    runtime.pipeline.subscription_repo.add(subscription)
    task, _ = runtime.pipeline.store.create_task(subscription)
    callbacks = runtime.pipeline.job_center
    worker_sql = []
    runtime.job_conn.set_trace_callback(worker_sql.append)
    identifiers = []
    try:
        with pytest.raises(RuntimeError, match="owner rollback"):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                runtime.pipeline.store.transition(
                    task["id"], TaskState.SEARCHING, "search", "owner write", commit=False
                )
                identifiers.append(callbacks.enqueue_metadata_scrape(
                    tmdb_id=subscription["tmdb_id"], kind="movie", source="test-owner"
                )["jobId"])
                identifiers.append(callbacks.enqueue_share_scan(
                    identifier, "https://115.com/s/owner-fixture?password=fixture", "test-owner"
                )["jobId"])
                identifiers.append(callbacks.enqueue_episode_metadata(90000+len(identifiers), "auto")["jobId"])
                assert conn.in_transaction
                assert all(runtime.pipeline_enqueue.store.get(item)["state"] == "queued"
                           for item in identifiers)
                assert worker_sql == []
                raise RuntimeError("owner rollback")
        assert runtime.pipeline.store.get_task(task["id"])["state"] == "pending_search"
        for identifier in identifiers:
            assert conn.execute("SELECT 1 FROM job_run WHERE id=?", (identifier,)).fetchone() is None
            assert conn.execute("SELECT 1 FROM job_event WHERE job_id=?", (identifier,)).fetchone() is None
        assert worker_sql == []
    finally:
        runtime.job_conn.set_trace_callback(None)
        client.__exit__(None, None, None)


def test_no_suspension_inside_sqlite_transactions():
    """Job lanes may interleave only outside a shared connection's transaction."""
    import ast
    from pathlib import Path

    def transaction(expr):
        if isinstance(expr, ast.Call):
            return ast.unparse(expr.func).split(".")[-1] in {"write_transaction", "local_write_transaction"}
        if isinstance(expr, (ast.Name, ast.Attribute)):
            name = ast.unparse(expr).split(".")[-1]
            return name == "conn" or name.endswith("_conn")
        return False

    violations = []
    for path in (Path(__file__).resolve().parents[1] / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.With) or not any(transaction(item.context_expr) for item in node.items):
                continue
            for child in ast.walk(node):
                if isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
                    violations.append(f"{path.name}:{child.lineno}")
    assert not violations, violations

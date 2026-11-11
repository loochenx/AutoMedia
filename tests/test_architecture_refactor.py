import asyncio
from types import SimpleNamespace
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
from app.services.settings import SettingsApplicationService


def authenticated_client(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    client = TestClient(main.app)
    client.__enter__()
    login = client.post(
        "/api/v1/auth/login",
        json={"password": "correct-horse-battery-staple"},
    )
    return client, login.json()["csrfToken"]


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
    client, csrf = authenticated_client(monkeypatch)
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


def test_settings_service_secret_merge_clear_and_validation(monkeypatch):
    runtime = SimpleNamespace(config=AppConfig(), reload_config=lambda: None)
    service = SettingsApplicationService(runtime)
    saved = []
    monkeypatch.setattr(
        "app.services.settings.CredentialStore.load",
        lambda: {
            "tmdb.api_key": "old-tmdb",
            "telegram.bot.token": "old-bot",
            "pansou.api_token": "old-pansou",
            "telegram.bot.chat.default": "old-chat",
        },
    )
    monkeypatch.setattr(
        "app.services.settings.save_config_and_secrets",
        lambda config, secrets: saved.append((config, dict(secrets))),
    )
    monkeypatch.setattr(
        "app.services.settings.TMDBClient.ping", AsyncMock(return_value=False)
    )
    target, warning = asyncio.run(service.update({
        "redirectBaseURL": "https://media.example.test",
        "resourcePrewarmScope": "missing",
        "tempDir": "/incoming",
        "targetDir": "/Media",
        "localMediaRoot": "/media",
        "tmdbAPIKey": "new-tmdb",
        "tgBotToken": "new-bot",
        "pansouToken": "new-pansou",
        "tgChatId": " 9988 ",
        "telegramAPIId": "12345678",
        "telegramAPIHash": "12345678901234567890abcdef",
    }))
    assert target.redirectBaseURL == "https://media.example.test"
    assert warning and "TMDB" in warning
    assert saved[-1][1]["telegram.bot.chat.default"] == "9988"
    assert saved[-1][1]["telegram.user.api_id"] == "12345678"

    asyncio.run(service.update({
        "clearTMDBAPIKey": True,
        "clearTgBotToken": True,
        "clearPansouToken": True,
        "clearTelegramAPICredentials": True,
        "tgChatId": "",
    }))
    cleared = saved[-1][1]
    assert "tmdb.api_key" not in cleared
    assert "telegram.bot.token" not in cleared
    assert "pansou.api_token" not in cleared
    assert "telegram.user.api_id" not in cleared
    assert "telegram.bot.chat.default" not in cleared

    invalid_values = [
        {"redirectBaseURL": "javascript:bad"},
        {"redirectBaseURL": "http://127.0.0.1:11580"},
        {"redirectBaseURL": "http://localhost:11580"},
        {"embyBaseURL": "javascript:bad"},
        # Loopback inside the container is the container, not the host Emby.
        {"embyBaseURL": "http://127.0.0.1:8096"},
        # 空值不是「未配置」而是「所有元数据查询静默失效」，必须拒绝。
        {"tmdbAPIBaseURL": ""},
        {"tmdbAPIBaseURL": "api.tmdb.org"},
        {"resourcePrewarmScope": "everything"},
        {"organizeDedupeRule": "whatever"},
        {"organizeDedupeRule": ""},
        {"tempDir": "relative"},
        {"targetDir": "relative"},
        {"tempDir": "/"},
        {"targetDir": "/"},
        {"localMediaRoot": "relative"},
        {"telegramAPIId": "bad", "telegramAPIHash": "short"},
        # 保留期是一份固定档位清单，不是区间：一个没测过的值会一路走进 SQL 的
        # cutoff 或者 deque 的 maxlen，然后在离配置很远的地方出问题。
        {"jobRetentionDays": 7},
        {"jobRetentionDays": -1},
        {"jobRetentionDays": "forever"},
        {"taskEventRetentionDays": 10},
        {"logBufferSize": 999999},
    ]
    for values in invalid_values:
        with pytest.raises(ValueError):
            asyncio.run(service.update(values))

    target, _ = asyncio.run(service.update({"tempDir": "", "targetDir": ""}))
    assert target.tempDir == ""

    target, _ = asyncio.run(service.update({
        "jobRetentionDays": 365,
        "taskEventRetentionDays": 90,
        "logBufferSize": 500,
    }))
    assert target.jobRetentionDays == 365
    assert target.taskEventRetentionDays == 90
    assert target.logBufferSize == 500
    # 0 是「永久保留」，不是「立刻删光」，所以它必须是合法档位。
    target, _ = asyncio.run(service.update({"jobRetentionDays": 0}))
    assert target.jobRetentionDays == 0

    # Blank is how the Emby interception is turned off, so it has to survive
    # the same validation that rejects a malformed address.
    target, _ = asyncio.run(service.update({"embyBaseURL": "http://172.17.0.1:8096"}))
    assert target.embyBaseURL == "http://172.17.0.1:8096"
    target, _ = asyncio.run(service.update({"embyBaseURL": ""}))
    assert target.embyBaseURL == ""
    assert target.targetDir == ""

    # 没填就落在能直连的官方备用域名上；填了就照填的走。
    assert target.tmdbAPIBaseURL == "https://api.tmdb.org/3"
    target, _ = asyncio.run(
        service.update({"tmdbAPIBaseURL": "https://api.themoviedb.org/3"})
    )
    assert target.tmdbAPIBaseURL == "https://api.themoviedb.org/3"

    # 整理去重默认按画质排，因为体积大不等于画质好；改成体积优先要能存住。
    assert target.organizeDedupeRule == "quality"
    target, _ = asyncio.run(service.update({"organizeDedupeRule": "size"}))
    assert target.organizeDedupeRule == "size"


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

from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
from fastapi.testclient import TestClient

import app.main as main
import app.routes.integrations as integration_routes
import app.routes.notifications as notification_routes
import app.routes.subscriptions as subscription_routes
from app.application.subscription_queries import task_episode_fields
from app.config import AppConfig
from app.domain import TaskState
from app.runtime import AppServices


def _client(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    client = TestClient(main.app)
    client.__enter__()
    import tempfile
    from pathlib import Path
    from current_pipeline import configure_delivery
    engine = main.services.pipeline
    engine.config.localMediaRoot = str(Path(tempfile.mkdtemp(prefix="automedia-surface-media-")).resolve() / "media")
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
    return client, {"X-CSRF-Token": login.json()["csrfToken"]}


# 发布名解析器会把标题里任何一处 ``e`` 加数字当成集号，这是它的本分——
# ``EP12``、``E12`` 都得认。麻烦的是 ``uuid4().hex`` 迟早会自己拼出这个形状。
_TOKEN_ALPHABET = "abcdfghijkmnpqrtuvwxyz"


def unique_token(length: int = 10) -> str:
    """随机后缀，但不会被发布名解析器读成别的意思。

    ``候选刷新剧319cdfe550 S01E06`` 里的 ``e550`` 就被读成了第二个集号，资源的
    覆盖从 ``{6}`` 变成 ``{6, 550}``，人工刷新于是选不出第 6 集的候选。600 次
    抽样里中了 42 次——CI 上就是每十几趟无缘无故挂一次，本地还很难重现。
    数字和 ``e``/``s`` 全避开，唯一性由 uuid 的熵保证。
    """

    value = uuid.uuid4().int
    token = []
    for _ in range(length):
        value, index = divmod(value, len(_TOKEN_ALPHABET))
        token.append(_TOKEN_ALPHABET[index])
    return "".join(token)


def test_management_read_models_and_validation_branches(monkeypatch):
    monkeypatch.setattr(
        integration_routes.Pan115Client,
        "folders",
        AsyncMock(return_value={"currentCid": "0", "currentPath": "", "folders": [], "crumbs": []}),
    )
    client, headers = _client(monkeypatch)
    try:
        successful_gets = [
            "/api/v1/dashboard",
            "/api/v1/system/connections",
            "/api/v1/library",
            "/api/v1/library/options",
            "/api/v1/subscriptions",
            "/api/v1/tasks",
            "/api/v1/operations",
            "/api/v1/resources",
            "/api/v1/resources/stats",
            "/api/v1/jobs/summary",
            "/api/v1/jobs",
            "/api/v1/jobs/track",
            "/api/v1/notifications",
            "/api/v1/drives",
            "/api/v1/drives/115/risk-status",
            "/api/v1/settings",
            "/api/v1/telegram/account",
            "/api/v1/telegram/auth/qr/status",
            "/api/v1/telegram/channels",
            "/api/v1/telegram/stats",
            "/api/v1/system/status",
            "/api/v1/system/version",
            "/api/v1/logs",
        ]
        for path in successful_gets:
            assert client.get(path).status_code == 200, path
        assert client.get("/dashboard").status_code == 200
        assert client.get("/resources?state=available").status_code == 200
        assert client.get("/assets/missing.js").status_code == 404

        assert client.get("/api/v1/jobs?module=bad").status_code == 400
        assert client.get("/api/v1/jobs?state=bad").status_code == 400
        assert client.get("/api/v1/jobs?states=failed,bad").status_code == 400
        assert client.get("/api/v1/jobs?attention=bad").status_code == 422
        assert client.get(
            "/api/v1/jobs?states=waiting_user,failed"
        ).status_code == 200
        assert client.get("/api/v1/resources?sort=bad").status_code == 400
        assert client.get("/api/v1/resources?accessCode=bad").status_code == 400
        assert client.get("/api/v1/resources?sourceState=bad").status_code == 400
        assert client.get("/api/v1/jobs/missing").status_code == 404
        assert client.post("/api/v1/jobs/missing/retry", headers=headers).status_code == 404
        assert client.post("/api/v1/jobs/missing/cancel", headers=headers).status_code == 404
        assert client.get("/api/v1/resources/missing").status_code == 404
        assert client.get("/api/v1/tasks/missing").status_code == 404
        assert client.get("/api/v1/subscriptions/missing").status_code == 404
        assert client.get("/api/v1/library/missing").status_code == 404
        assert client.get("/api/v1/drives/115/folders").status_code in {200, 400}
        assert client.get("/api/v1/servers/missing/libraries").status_code == 404
        assert client.patch(
            "/api/v1/telegram/channels/missing", headers=headers, json={}
        ).status_code == 404
        assert client.delete(
            "/api/v1/telegram/channels/missing", headers=headers
        ).status_code == 404
        assert client.post(
            "/api/v1/resources/check", headers=headers, json={"resourceIds": []}
        ).status_code == 400
        assert client.post(
            "/api/v1/resources/recheck-permanent",
            headers=headers,
            json={"resourceIds": []},
        ).status_code == 400
        assert client.post(
            "/api/v1/telegram/sync",
            headers=headers,
            json={"channelId": "missing", "mode": "bad"},
        ).status_code == 400
        recent = client.post("/api/v1/telegram/index/recent", headers=headers)
        assert recent.status_code == 202
        assert recent.json()["jobId"]
        assert client.get("/api/v1/telegram/index/status").status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_a_dead_lane_is_the_one_failure_no_page_can_show(monkeypatch):
    """作业停了，每一页看起来都跟「闲着」一模一样，只有这里说得出来。"""

    monkeypatch.setenv("AUTOMEDIA_DISABLE_WORKER", "false")
    running = SimpleNamespace(done=lambda: False)
    stopped = SimpleNamespace(done=lambda: True)
    services = SimpleNamespace(
        pipeline=SimpleNamespace(worker_task=running), scheduler=SimpleNamespace(task=running),
        jobs=SimpleNamespace(worker_tasks={
            "system": [running], "resources": [stopped], "sync": [],
        }),
    )
    assert notification_routes._halted_workers(services) == ["资源作业", "同步作业"]

    services.scheduler.task = None
    assert "定时调度" in notification_routes._halted_workers(services)

    # 显式关掉 worker 的部署（测试环境就是一个）不该天天报「执行器已停止」。
    monkeypatch.setenv("AUTOMEDIA_DISABLE_WORKER", "true")
    assert notification_routes._halted_workers(services) == []


def test_notifications_separate_what_happened_from_what_is_wrong(monkeypatch):
    """事件计未读，现状不计——否则熔断的二十分钟里红点一直亮着。"""

    drive_id = f"bell-{uuid.uuid4()}"
    main.services.db_cloud_repo.add({
        "id": drive_id,
        "name": "铃铛测试 115",
        "kind": "pan115",
        "is_default": False,
        "configs": {"cookie": "UID=test"},
    })
    main.services.api_fallback_conn.execute(
        """INSERT INTO pan115_runtime_state (drive_id, credential_valid, updated_at)
           VALUES (?, 0, ?)
           ON CONFLICT(drive_id) DO UPDATE SET credential_valid = 0""",
        (drive_id, "2026-09-01T00:00:00+00:00"),
    )
    main.services.api_fallback_conn.commit()
    client, headers = _client(monkeypatch)
    try:
        def invalid_cookie(payload):
            return any(
                item["id"] == f"pan115:{drive_id}:credential"
                and item["tone"] == "danger"
                for item in payload["conditions"]
            )

        connections = client.get("/api/v1/system/connections").json()
        assert any(
            item["credentialConfigured"] and item["credentialValid"] is False
            for item in connections["pan115"]
        )
        assert all(set(item) == {
            "credentialConfigured", "credentialValid", "circuitState", "circuitUntil",
        } for item in connections["pan115"])

        assert invalid_cookie(client.get("/api/v1/notifications").json())

        assert client.post("/api/v1/notifications/read").status_code == 403
        marked = client.post("/api/v1/notifications/read", headers=headers)
        assert marked.status_code == 200
        assert marked.json()["unread"] == 0

        assert client.post("/api/v1/notifications/clear").status_code == 403
        cleared = client.post("/api/v1/notifications/clear", headers=headers)
        assert cleared.status_code == 200
        after = client.get("/api/v1/notifications").json()
        assert after["unread"] == 0
        assert after["items"] == []
        assert invalid_cookie(after)
        assert client.get("/api/v1/notifications?limit=0").status_code == 422
    finally:
        client.__exit__(None, None, None)
        main.services.db_cloud_repo.delete(drive_id)


def test_pan115_multi_app_capability_probe_and_explicit_transfer_test(monkeypatch):
    drive_id = f"capability-{uuid.uuid4()}"
    main.services.db_cloud_repo.add({
        "id": drive_id,
        "name": "能力测试 115",
        "kind": "pan115",
        "is_default": False,
        "configs": {"cookie": "UID=test", "loginApp": "web"},
    })
    monkeypatch.setattr(
        integration_routes.Pan115Client,
        "probe_capabilities",
        AsyncMock(return_value={
            "credentialValid": True,
            "loginApp": "web",
            "capabilities": {
                "account": "ok", "files": "ok", "folders": "ok",
                "receiveHistory": "ok", "shareReceive": "unknown",
            },
            "lastErrorCode": None,
        }),
    )
    monkeypatch.setattr(
        integration_routes.Pan115Client,
        "share_receive",
        AsyncMock(return_value={
            "accepted": True,
            "duplicate": False,
            "state": "pending",
            "providerReceiveId": "receive-test",
            "providerProgress": 0,
            "providerCode": None,
            "providerMessage": None,
        }),
    )
    monkeypatch.setattr(
        integration_routes.Pan115Client,
        "_share_file_ids",
        AsyncMock(return_value=["file-test"]),
    )
    client, headers = _client(monkeypatch)
    try:
        assert client.post(f"/api/v1/drives/{drive_id}/capabilities/check").status_code == 403
        checked = client.post(f"/api/v1/drives/{drive_id}/capabilities/check", headers=headers)
        assert checked.status_code == 200
        assert checked.json()["capabilities"]["shareReceive"] == "unknown"
        tested_account = client.post(f"/api/v1/drives/{drive_id}/test", headers=headers)
        assert tested_account.status_code == 200
        assert tested_account.json()["credentialValid"] is True
        # A real 115 task requires explicit confirmation on the API itself,
        # not only in the console.
        assert client.post(
            f"/api/v1/drives/{drive_id}/transfer-test",
            headers=headers,
            json={"shareUrl": "https://115.com/s/test-share", "targetCid": "0"},
        ).status_code == 400
        tested = client.post(
            f"/api/v1/drives/{drive_id}/transfer-test",
            headers=headers,
            json={"shareUrl": "https://115.com/s/test-share", "targetCid": "0", "confirm": True},
        )
        assert tested.status_code == 200
        assert tested.json()["transferState"] == "processing"
        assert tested.json()["providerReceiveId"] == "receive-test"
        assert client.post(
            f"/api/v1/drives/{drive_id}/transfer-test",
            headers=headers,
            json={"shareUrl": "https://example.com/s/not-115", "targetCid": "0", "confirm": True},
        ).status_code == 400
        # A lookalike host must not pass the 115 share check.
        assert client.post(
            f"/api/v1/drives/{drive_id}/transfer-test",
            headers=headers,
            json={"shareUrl": "https://evil-115.com.example.net/s/abc", "targetCid": "0", "confirm": True},
        ).status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_pan115_qr_image_is_served_from_authenticated_api(monkeypatch):
    monkeypatch.setattr(
        integration_routes.Pan115QRLogin,
        "get_qr_image",
        AsyncMock(return_value=httpx.Response(
            200,
            content=b"png-bytes",
            headers={"content-type": "image/png"},
            request=httpx.Request("GET", "https://qrcodeapi.115.com/qrcode"),
        )),
    )
    client, _headers = _client(monkeypatch)
    try:
        response = client.get("/api/v1/drives/115/qrcode/image?uid=short-lived&app=android")
        assert response.status_code == 200
        assert response.content == b"png-bytes"
        assert response.headers["content-type"].startswith("image/png")
        assert response.headers["cache-control"] == "no-store, max-age=0"
    finally:
        client.__exit__(None, None, None)


def test_subscription_resource_job_and_mapping_api_lifecycle(monkeypatch):
    client, headers = _client(monkeypatch)
    tmdb_id = int(uuid.uuid4().int % 1_000_000_000)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={
                "title": "接口生命周期电影",
                "tmdbId": tmdb_id,
                "kind": "movie",
                "category": "电影",
            },
        )
        assert created.status_code == 200
        assert "reconcileToken" not in created.json()
        subscription_id = created.json()["id"]
        assert client.get(f"/api/v1/subscriptions/{subscription_id}").status_code == 200
        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"enabled": True, "resolution": "1080p"},
        ).status_code == 200
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/reconcile",
            headers=headers,
        ).status_code == 202
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/prewarm",
            headers=headers,
        ).status_code == 202
        restart = client.post(
            f"/api/v1/subscriptions/{subscription_id}/restart",
            headers=headers,
        )
        assert restart.status_code == 202
        assert restart.json()["jobId"]
        duplicate_restart = client.post(
            f"/api/v1/subscriptions/{subscription_id}/restart",
            headers=headers,
        )
        assert duplicate_restart.status_code == 202
        assert duplicate_restart.json()["deduplicated"] is True

        subscription = next(
            item
            for item in main.services.db_subscription_repo.fetch_all()
            if item["id"] == subscription_id
        )
        task, _ = main.services.pipeline.store.create_task(subscription, 0, 0)
        task_id = task["id"]
        main.services.pipeline.store.set_fields(task_id, pickcode="private-pickcode")
        detail = client.get(f"/api/v1/tasks/{task_id}")
        assert detail.status_code == 200
        assert {"pickcode", "organizerProofJson", "deliveryContextJson", "drivembyGateJson"}.isdisjoint(detail.json())
        assert main.services.pipeline.store.get_task(task_id)["pickcode"] == "private-pickcode"
        assert client.get(f"/api/v1/tasks/{task_id}/candidates").status_code == 200
        assert client.post(
            f"/api/v1/tasks/{task_id}/candidates/check", headers=headers
        ).status_code == 200
        assert client.post(
            "/api/v1/tasks/batch-retry",
            headers=headers,
            json={"taskIds": [task_id]},
        ).status_code == 202

        share_code = f"surface-{uuid.uuid4()}"
        resource_id, origin_id = main.services.pipeline.resources.ingest(
            "telegram",
            "接口资源",
            f"https://115.com/s/{share_code}",
            source_key=f"surface:{share_code}",
            source_name="接口频道",
            access_code="1234",
        )
        assert client.get(f"/api/v1/resources/{resource_id}").status_code == 200
        assert client.post(
            f"/api/v1/resources/{resource_id}/origins/{origin_id}/reveal-access",
            headers=headers,
        ).status_code == 404
        check = client.post(
            "/api/v1/resources/check",
            headers=headers,
            json={"resourceIds": [resource_id], "force": True},
        )
        assert check.status_code == 202
        job_id = check.json()["jobId"]
        assert client.get(f"/api/v1/jobs/{job_id}").status_code == 200
        assert client.post(
            f"/api/v1/jobs/{job_id}/cancel", headers=headers
        ).status_code == 200

        assert client.get("/api/v1/library-mappings").status_code == 404
        assert client.delete(
            f"/api/v1/subscriptions/{subscription_id}", headers=headers
        ).status_code == 200
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/restart", headers=headers
        ).status_code == 409
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/restore", headers=headers
        ).status_code == 200
        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"enabled": False},
        ).status_code == 200
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/restart", headers=headers
        ).status_code == 409
    finally:
        client.__exit__(None, None, None)


def test_update_subscription_ignores_explicit_null_and_validates_range(monkeypatch):
    """PUT 传显式 null 等于没传，不该把已有值抹掉，也不该把 int(None) 炸成 500。"""
    client, headers = _client(monkeypatch)
    tmdb_id = int(uuid.uuid4().int % 1_000_000_000)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={"title": "范围校验用剧集", "tmdbId": tmdb_id, "kind": "tv", "season": 2},
        )
        assert created.status_code == 200
        subscription_id = created.json()["id"]

        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"enabled": False},
        ).status_code == 200
        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"enabled": None},
        ).status_code == 200
        row = main.services.db_conn.execute(
            "SELECT enabled, season FROM subscription WHERE id = ?", (subscription_id,)
        ).fetchone()
        assert row["enabled"] == 0
        assert row["season"] == 2

        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"season": None},
        ).status_code == 200
        row = main.services.db_conn.execute(
            "SELECT season FROM subscription WHERE id = ?", (subscription_id,)
        ).fetchone()
        assert row["season"] == 2

        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"season": -1},
        ).status_code == 422
        assert client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"startEpisode": 0},
        ).status_code == 422

        assert client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={
                "title": "起始集数越界",
                "tmdbId": tmdb_id + 1,
                "kind": "tv",
                "startEpisode": 0,
            },
        ).status_code == 422
    finally:
        client.__exit__(None, None, None)






def test_drive_and_server_crud_with_mocked_connection_checks(monkeypatch):
    monkeypatch.setattr(
        integration_routes.Pan115Client, "ping", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        integration_routes.Pan115Client,
        "folders",
        AsyncMock(return_value={"currentCid": "0", "currentPath": "", "folders": [], "crumbs": []}),
    )
    # Patch the class, not main.services: that is a ServiceProxy which drops
    # its AppServices when the client shuts down, so an instance-level patch
    # is undone into a bound method of an object nobody uses any more — and
    # every later reload_config() then updates that dead object instead.
    monkeypatch.setattr(AppServices, "reload_config", lambda self: None)
    client, headers = _client(monkeypatch)
    try:
        drive = client.post(
            "/api/v1/drives",
            headers=headers,
            json={
                "name": "测试 115",
                "kind": "pan115",
                "pan115": {"cookie": "UID=test"},
            },
        )
        assert drive.status_code == 400
        assert "扫码" in drive.json()["detail"]
        drive_id = "drive-crud-test"
        main.services.db_cloud_repo.add({
            "id": drive_id,
            "name": "测试 115",
            "kind": "pan115",
            "configs": {"cookie": "UID=test", "userAgent": "custom-agent"},
            "is_default": True,
        })
        folders = client.get("/api/v1/drives/115/folders")
        assert folders.status_code == 200
        assert folders.json()["driveId"] == drive_id
        assert folders.json()["driveName"] == "测试 115"
        assert client.get(
            "/api/v1/drives/115/folders?drive_id=not-default"
        ).status_code == 400
        assert client.put(
            f"/api/v1/drives/{drive_id}",
            headers=headers,
            json={"name": "新名称", "clearCookie": True, "clearUserAgent": True},
        ).status_code == 200
        assert not main.services.db_conn.execute(
            "SELECT 1 FROM cloud_drive_config WHERE drive_id=? AND key IN ('cookie', 'userAgent')", (drive_id,)
        ).fetchone()
        assert client.delete(
            f"/api/v1/drives/{drive_id}", headers=headers
        ).status_code == 200
        assert client.post(
            "/api/v1/drives",
            headers=headers,
            json={"name": "错误", "kind": "unknown"},
        ).status_code == 400
        # OpenList 支持已下线：既不能新建，也不能靠 make_drive_client 的
        # ValueError 一路冒成 500——路由层必须转成 4xx。
        openlist_create = client.post(
            "/api/v1/drives",
            headers=headers,
            json={"name": "错误", "kind": "openlist"},
        )
        assert openlist_create.status_code == 400
        assert "不支持" in openlist_create.json()["detail"]
        stale_drive_id = "drive-openlist-leftover"
        main.services.db_cloud_repo.add({
            "id": stale_drive_id,
            "name": "遗留 OpenList",
            "kind": "openlist",
            "configs": {},
            "is_default": False,
        })
        openlist_test = client.post(
            f"/api/v1/drives/{stale_drive_id}/test", headers=headers
        )
        assert openlist_test.status_code == 400
        assert "不支持" in openlist_test.json()["detail"]
        assert client.delete(
            f"/api/v1/drives/{stale_drive_id}", headers=headers
        ).status_code == 200

        assert client.post("/api/v1/servers", headers=headers, json={}).status_code == 404
    finally:
        client.__exit__(None, None, None)




def test_manual_candidate_refresh_api_reads_only_the_structured_catalog(monkeypatch):
    client, headers = _client(monkeypatch)
    unique = unique_token()
    subscription = {
        "id": f"candidate-refresh-{unique}", "title": f"候选刷新剧{unique}",
        "original_title": f"Candidate Refresh {unique}", "tmdb_id": 700000000,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集", "aliases": "",
    }
    try:
        main.services.db_subscription_repo.add(subscription)
        task, _ = main.services.pipeline.store.create_task(subscription, 1, 6)
        main.services.pipeline.store.transition(
            task["id"], TaskState.SEARCHING, "search", "测试进入检索",
        )
        main.services.pipeline.store.transition(
            task["id"], TaskState.AWAITING_SELECTION, "search", "测试人工选源",
        )
        resource_id, _ = main.services.pipeline.resources.ingest(
            "telegram", f"候选刷新剧{unique} S01E06", f"https://115.com/s/{unique}",
            source_key=f"candidate-refresh:{unique}", source_name="测试频道",
        )
        main.services.pipeline.resources.classify_for_subscription(subscription)

        response = client.post(
            f"/api/v1/tasks/{task['id']}/candidates/refresh", headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["changed"] is True
        assert response.json()["candidateCount"] == 1
        candidates = client.get(f"/api/v1/tasks/{task['id']}/candidates")
        assert candidates.status_code == 200
        assert candidates.json()[0]["resourceId"] == resource_id
        assert client.post(
            f"/api/v1/tasks/{task['id']}/candidates/refresh", headers=headers,
        ).json()["changed"] is False
    finally:
        client.__exit__(None, None, None)


def test_telegram_management_api_success_paths(monkeypatch):
    source = main.services.telegram_source
    preview = [{
        "status": "available",
        "channelId": "998877",
        "title": "接口测试频道",
        "username": "surface_channel",
        "kind": "public",
        "display": "接口测试频道 · @surface_channel · 公共频道",
        "canSave": True,
    }]
    monkeypatch.setattr(
        source, "start_qr", AsyncMock(return_value={"status": "pending"})
    )
    monkeypatch.setattr(
        source, "submit_2fa", AsyncMock(return_value={"status": "completed"})
    )
    monkeypatch.setattr(source, "logout", AsyncMock())
    monkeypatch.setattr(source, "preview_channels", AsyncMock(return_value=preview))
    client, headers = _client(monkeypatch)
    try:
        assert client.post("/api/v1/telegram/auth/qr", headers=headers).status_code == 200
        assert client.post(
            "/api/v1/telegram/auth/2fa",
            headers=headers,
            json={"password": "secret"},
        ).status_code == 200
        assert client.post(
            "/api/v1/telegram/auth/logout", headers=headers
        ).status_code == 200
        assert client.post(
            "/api/v1/telegram/channels/preview",
            headers=headers,
            json={"raw": "@surface_channel"},
        ).status_code == 200
        added = client.post(
            "/api/v1/telegram/channels",
            headers=headers,
            json={
                "raw": "@surface_channel",
                "category": "影视",
                "trustScore": 88,
            },
        )
        assert added.status_code == 200
        channel = next(
            item for item in added.json()["channels"]
            if item["channelId"] == "998877"
        )
        assert client.patch(
            f"/api/v1/telegram/channels/{channel['id']}",
            headers=headers,
            json={"enabled": False, "trustScore": 120, "category": "精选"},
        ).status_code == 200
        assert client.post(
            "/api/v1/telegram/sync",
            headers=headers,
            json={"channelId": channel["id"], "mode": "incremental"},
        ).status_code == 202
        assert client.post(
            "/api/v1/telegram/index/clear",
            headers=headers,
            json={"channelId": channel["id"]},
        ).status_code == 202
        assert client.delete(
            f"/api/v1/telegram/channels/{channel['id']}", headers=headers
        ).status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_tmdb_host_is_offered_as_a_closed_choice_with_its_own_proxy_switch(monkeypatch):
    client, headers = _client(monkeypatch)
    # services.config is a process-wide singleton; put it back so the rest of
    # the suite does not inherit this test's TMDB settings.
    restore = (
        main.services.config.tmdbAPIBaseURL,
        main.services.config.tmdbUseProxy,
    )
    try:
        settings = client.get("/api/v1/settings").json()
        # 前端把这一项做成下拉，选项由后端给，免得两边各存一份域名。
        assert settings["tmdbAPIBaseURLChoices"] == [
            "https://api.tmdb.org/3",
            "https://api.themoviedb.org/3",
        ]
        assert settings["tmdbAPIBaseURL"] in settings["tmdbAPIBaseURLChoices"]
        assert settings["tmdbUseProxy"] is True

        assert client.patch(
            "/api/v1/settings", json={"tmdbUseProxy": False}, headers=headers
        ).status_code == 200
        assert client.get("/api/v1/settings").json()["tmdbUseProxy"] is False

        # 手改进 config.json 的自定义地址不能被下拉吞掉。
        main.services.config.tmdbAPIBaseURL = "https://tmdb.example.com/3"
        choices = client.get("/api/v1/settings").json()["tmdbAPIBaseURLChoices"]
        assert choices[-1] == "https://tmdb.example.com/3"
        assert len(choices) == 3
    finally:
        (
            main.services.config.tmdbAPIBaseURL,
            main.services.config.tmdbUseProxy,
        ) = restore
        client.__exit__(None, None, None)


def test_retention_settings_read_back_what_was_saved(monkeypatch):
    # 读接口曾漏掉这三项，配置中心只能退回前端写死的默认值：生产上时间线
    # 保留期是 30 天，页面却显示「永久保留」。所以存的全用非默认值。
    # 时间线此前从不清理，没写过这项的旧配置必须读成永久——升级那天不该有人的
    # 历史被悄悄删掉。
    assert AppConfig().taskEventRetentionDays == 0
    client, headers = _client(monkeypatch)
    keys = ("jobRetentionDays", "taskEventRetentionDays", "logBufferSize")
    original = client.get("/api/v1/settings").json()
    try:
        saved = {"jobRetentionDays": 90, "taskEventRetentionDays": 30, "logBufferSize": 5000}
        assert client.patch("/api/v1/settings", json=saved, headers=headers).status_code == 200
        current = client.get("/api/v1/settings").json()
        assert {key: current[key] for key in keys} == saved
    finally:
        client.patch(
            "/api/v1/settings",
            json={key: original[key] for key in keys},
            headers=headers,
        )
        client.__exit__(None, None, None)


def test_strm_orphan_cleanup_only_touches_what_the_last_scan_listed(monkeypatch, tmp_path):
    """删文件的入口只认三样：在快照里、在媒体根下、是 .strm。"""
    client, headers = _client(monkeypatch)
    try:
        media_root = tmp_path / "media"
        (media_root / "剧集").mkdir(parents=True)
        monkeypatch.setattr(main.services.config, "localMediaRoot", str(media_root))
        from app.application.asset_inventory import register_root
        root = register_root(main.services.db_conn.connection(), media_root, initialize_marker=True, mount_confirmed=True)
        main.services.config.inventory = {"source":"filesystem", "rootId":root["id"], "bindingVersion":1}
        repo = main.services.db_strm_orphan_repo

        orphan = media_root / "剧集" / "旧集.strm"
        orphan.write_text("http://x/redirect?path=%2Fa.mkv&pickcode=p", encoding="utf-8")
        # 快照里也列着，但它不是 STRM：媒体文件不能从这个入口消失。
        video = media_root / "剧集" / "真片.mkv"
        video.write_text("binary", encoding="utf-8")
        outside = tmp_path / "别处.strm"
        outside.write_text("x", encoding="utf-8")
        from app.services.strm_plan import build_plan
        preview = build_plan([], target_root="/Media", local_root=media_root,
                             base_url="http://nas:11580", drive_id="drive")
        repo.replace_all("scan-1", [
            *preview.orphans, {"path": str(video)}, {"path": str(outside)},
        ])

        listed = client.get("/api/v1/system/strm/orphans").json()["items"]
        assert {item["path"] for item in listed} == {
            str(orphan), str(video), str(outside)
        }

        never_scanned = media_root / "剧集" / "没扫到.strm"
        never_scanned.write_text("x", encoding="utf-8")
        result = client.post(
            "/api/v1/system/strm/orphans/delete",
            json={"paths": [
                str(orphan), str(video), str(outside), str(never_scanned),
            ]},
            headers=headers,
        ).json()

        assert result["deleted"] == 1
        assert not orphan.exists()
        assert video.exists() and outside.exists() and never_scanned.exists()
        assert set(result["rejected"]) == {
            str(video), str(outside), str(never_scanned)
        }
        # 删掉的那条要从快照里消失，剩下的原样留着。
        assert {row["path"] for row in repo.fetch_all()} == {str(video), str(outside)}
        repo.replace_all("scan-1", [])
    finally:
        client.__exit__(None, None, None)


def test_metadata_rebuild_accepts_a_force_flag(monkeypatch):
    client, headers = _client(monkeypatch)
    try:
        calls = []
        monkeypatch.setattr(
            main.services.api_jobs, "enqueue_metadata_scrape",
            lambda **kwargs: calls.append(kwargs) or {"jobId": "j"},
        )
        client.post("/api/v1/system/metadata/rebuild", headers=headers)
        client.post(
            "/api/v1/system/metadata/rebuild", json={"force": True}, headers=headers
        )
        assert [item["force"] for item in calls] == [False, True]
    finally:
        client.__exit__(None, None, None)


def test_strm_generate_passes_the_mode_through_and_rejects_unknown_ones(monkeypatch):
    """接管是单独一档，别的字符串一律不认——写入路径不接受即兴参数。"""
    client, headers = _client(monkeypatch)
    try:
        calls = []
        monkeypatch.setattr(
            main.services.api_jobs, "enqueue_strm_generate",
            lambda source, **kwargs: calls.append(kwargs) or {"jobId": "j"},
        )
        assert client.post(
            "/api/v1/system/strm/generate", headers=headers,
        ).status_code == 202
        client.post(
            "/api/v1/system/strm/generate",
            json={"mode": "apply"}, headers=headers,
        )
        client.post(
            "/api/v1/system/strm/generate",
            json={"mode": "takeover", "subpath": "剧集/某剧"}, headers=headers,
        )
        assert [(item["mode"], item["subpath"]) for item in calls] == [
            ("preview", None), ("apply", None), ("takeover", "剧集/某剧"),
        ]

        refused = client.post(
            "/api/v1/system/strm/generate",
            json={"mode": "wipe"}, headers=headers,
        )
        assert refused.status_code == 400
        assert len(calls) == 3
    finally:
        client.__exit__(None, None, None)


def test_search_result_carries_the_subscription_it_already_has(monkeypatch):
    """已订阅的搜索结果要能直接指回那条订阅。

    A boolean only lets the UI print "已订阅" and stop there.  Carrying the id
    is what makes clicking a result behave the same as clicking the same title
    in the list -- both land on the subscription itself.
    """
    unique = int(uuid.uuid4().int % 1_000_000_000)

    class Candidate:
        id = unique

        def to_dict(self):
            return {"id": self.id, "title": "同一部剧", "posterPath": "/s.jpg"}

    monkeypatch.setattr(main.services, "tmdb_client", SimpleNamespace(
        search_tv=AsyncMock(return_value=[Candidate()]),
        search_movie=AsyncMock(return_value=[]),
        media_details=AsyncMock(return_value={
            "id": unique, "title": "同一部剧", "posterPath": "/s.jpg",
        }),
    ))
    client, headers = _client(monkeypatch)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={"title": "同一部剧", "tmdbId": unique, "season": 1, "kind": "tv"},
        )
        assert created.status_code == 200
        subscription_id = created.json()["id"]

        hit = client.get("/api/v1/discovery/search?query=x&mediaType=tv").json()[0]
        assert hit["subscribed"] is True
        assert hit["subscriptionId"] == subscription_id

        detail = client.get(f"/api/v1/discovery/tv/{unique}").json()
        assert detail["subscriptionId"] == subscription_id
    finally:
        client.__exit__(None, None, None)




def test_episode_actions_offer_manual_selection_only_where_candidates_exist():
    """等待资源的那一集没有候选可选，给它的动作是「重新匹配」。

    ``_search`` 只有在候选列表为空时才把任务落到 ``waiting_resource``，所以那里
    的「人工选源」永远只能打开一个空列表；而 ``awaiting_selection`` 恰恰相反，
    它就是因为候选多于一条、自动选源不敢替人拿主意才停在那里的。
    """

    services = SimpleNamespace(job_read_model=SimpleNamespace(
        pipeline_function=lambda task: "search",
        pipeline_function_label=lambda task: "检索",
    ))

    def fields(state):
        return task_episode_fields(services.job_read_model, {"id": "t", "state": state})

    waiting = fields(TaskState.WAITING_RESOURCE.value)
    assert waiting["canSelectCandidate"] is False
    assert waiting["canResearch"] is True

    awaiting = fields(TaskState.AWAITING_SELECTION.value)
    assert awaiting["canSelectCandidate"] is True
    assert awaiting["canResearch"] is False

    # 其余状态两个动作都不给。
    for state in (TaskState.PENDING_SEARCH, TaskState.PENDING_TRANSFER, TaskState.FAILED):
        row = fields(state.value)
        assert row["canSelectCandidate"] is False
        assert row["canResearch"] is False


def test_historical_uncertain_reservation_does_not_offer_retry():
    services = SimpleNamespace(job_read_model=SimpleNamespace(
        pipeline_function=lambda task: "transfer",
        pipeline_function_label=lambda task: "转存",
    ))
    fields = task_episode_fields(services.job_read_model, {
        "id": "historical-uncertain",
        "state": TaskState.FAILED.value,
        "failure_stage": "transfer",
        "failure_code": "provider_unconfirmed",
        "failure_detail": "旧数据仍标记可重试",
        "retryable": 1,
        "delivery_reservation_id": "reservation-a",
    })

    assert fields["retryable"] is False
    assert fields["canRetry"] is False


def test_operations_endpoint_gates_telegram_actions_on_login(monkeypatch):
    """没登录 Telegram 的时候，那三条要在列表里，但标成不可用。

    从列表里藏掉是另一种坏：人会以为功能不存在。留着并说明原因，页面
    才能置灰并指向登录入口——而不是让人点了才收到一个失败作业。
    """
    client, headers = _client(monkeypatch)
    try:
        payload = client.get("/api/v1/operations", headers=headers).json()
        items = {item["id"]: item for item in payload["items"]}

        assert len(items) == 12
        telegram_ops = [
            "telegram.index.recent",
            "telegram.accesscode.backfill",
            "telegram.accesscode.reconcile",
        ]
        for op_id in telegram_ops:
            assert items[op_id]["available"] is False
            assert items[op_id]["unavailableReason"] == "Telegram 未登录"
            assert client.post(
                f"/api/v1/operations/{op_id}/run", headers=headers
            ).status_code == 409

        # 其余十条不受影响。
        assert items["strm.rebuild"]["available"] is True
        assert items["subscription.reconcile"]["available"] is True

        # 会动真文件的自己声明，界面据此决定弹不弹二次确认。整理临时目录
        # 算在里面：它把输掉的那份删进 115 回收站，比覆盖一个 .nfo 更难收回。
        assert items["strm.generate.apply"]["danger"] is True
        assert items["metadata.force"]["danger"] is True
        assert items["temp.organize"]["danger"] is True
        # 预演跟它同一个 kind，但一个文件都不动，不该跟着弹确认框。
        assert items["temp.organize.preview"]["danger"] is False
        assert items["strm.generate.preview"]["danger"] is False

        # 只有可定时的那四条带 cron。
        schedulable = {k for k, v in items.items() if v["schedulable"]}
        assert schedulable == {
            "subscription.reconcile", "resource.refresh", "temp.organize",
        }
        assert all(items[op_id]["cron"] for op_id in schedulable)

        # resource.refresh 额外带刷新概览，页面上那一行要显示队列深度。
        assert "detail" in items["resource.refresh"]
    finally:
        client.__exit__(None, None, None)


def test_running_an_operation_records_it_on_the_schedule_row(monkeypatch):
    """手动跑一次定时作业，也要记进 last_run_at。

    否则刚手动跑完，调度循环下一轮又会立刻按计划再排一次。
    """
    client, headers = _client(monkeypatch)
    try:
        assert client.post(
            "/api/v1/operations/temp.organize/run", headers=headers
        ).status_code == 202
        row = main.services.db_conn.execute(
            "SELECT last_run_at FROM automation_schedule WHERE id = 'temp.organize'"
        ).fetchone()
        assert row["last_run_at"]

        payload = client.get("/api/v1/operations", headers=headers).json()
        item = next(
            i for i in payload["items"] if i["id"] == "temp.organize"
        )
        assert item["active"]["state"] in ("queued", "running")
        assert item["active"]["source"] == "manual"
    finally:
        client.__exit__(None, None, None)


def test_log_time_window_compares_moments_not_strings(monkeypatch):
    """日志记的是本地时区，时间窗从作业记录来（UTC）。

    两边的 ISO 字符串直接比大小会差整整八小时——同一时刻的 `21:03+08:00`
    在字典序上大于 `13:07+00:00`，窗口会把该留的记录全筛掉。
    """

    client, _ = _client(monkeypatch)
    try:
        buffer = main.log_buffer_handler.buffer
        buffer.clear()
        for clock, message in (("20:58", "窗口之前"), ("21:03", "窗口之内"), ("21:12", "窗口之后")):
            buffer.append({
                "timestamp": f"2026-08-31T{clock}:00+08:00",
                "level": "INFO",
                "category": "job_center",
                "message": message,
            })

        items = client.get(
            "/api/v1/logs",
            params={
                "since": "2026-08-31T13:00:00+00:00",
                "until": "2026-08-31T13:07:00+00:00",
            },
        ).json()["items"]
        assert [item["message"] for item in items] == ["窗口之内"]

        # 端点单给一边也要成立：还在跑的作业只有起点。
        items = client.get(
            "/api/v1/logs", params={"since": "2026-08-31T13:00:00+00:00"}
        ).json()["items"]
        assert [item["message"] for item in items] == ["窗口之后", "窗口之内"]

        # Filter before pagination: info traffic must not displace recent failures.
        for level in ("WARNING", "ERROR", "CRITICAL"):
            buffer.append({"timestamp": "2026-08-31T21:06:00+08:00", "level": level,
                           "category": "job_center", "message": level})
        errors = client.get("/api/v1/logs", params={"level": "problems", "limit": 3}).json()["items"]
        assert [item["level"] for item in errors] == ["CRITICAL", "ERROR", "WARNING"]
        for _ in range(3):
            buffer.pop()

        # 解析不了的端点当没给，而不是把整页筛空。
        items = client.get("/api/v1/logs", params={"since": "上周"}).json()["items"]
        assert len(items) == 3
    finally:
        main.log_buffer_handler.buffer.clear()
        client.__exit__(None, None, None)


def test_dashboard_reports_the_next_scheduled_run(monkeypatch):
    """首页要回答「下一件事什么时候发生」，所以取的是最早的那一条，不是整张表。"""
    client, _ = _client(monkeypatch)
    try:
        conn = main.services.db_conn
        with conn:
            conn.execute("UPDATE automation_schedule SET enabled = 0, next_run_at = NULL")
            conn.execute(
                """UPDATE automation_schedule SET enabled = 1, next_run_at = ?
                    WHERE id = 'subscription.reconcile'""",
                ("2026-09-02T03:00:00+00:00",),
            )
        assert client.get("/api/v1/dashboard").json()["nextRun"] == {
            "id": "subscription.reconcile", "at": "2026-09-02T03:00:00+00:00",
        }

        # 停用的计划不该冒出来当「下一次」——它根本不会跑。
        with conn:
            conn.execute("UPDATE automation_schedule SET enabled = 0")
        assert client.get("/api/v1/dashboard").json()["nextRun"] is None
    finally:
        client.__exit__(None, None, None)


def test_bell_does_not_call_a_logged_in_telegram_account_logged_out():
    """现状条说的是「现在不对劲」，一条永远为真的现状就是噪音。

    成功登录写的是 "completed"，代码里没有任何地方写过 "authorized"，
    所以 ``status != "authorized"`` 恒成立——账号好好的，铃铛每次轮询
    都在喊「Telegram 未登录，频道索引已停」。
    """
    from app.services.telegram_source import TelegramSourceService

    def bell(status):
        services = SimpleNamespace(
            pipeline=SimpleNamespace(worker_task=None), scheduler=SimpleNamespace(task=None),
            jobs=SimpleNamespace(worker_tasks={}),
            db_conn=SimpleNamespace(
                execute=lambda _sql: SimpleNamespace(fetchall=lambda: [])
            ),
            db_cloud_repo=SimpleNamespace(fetch_all=lambda: []),
            telegram_source=SimpleNamespace(
                account_state=lambda: {"configured": True, "status": status},
                is_logged_in=TelegramSourceService.is_logged_in,
            ),
        )
        return [item["id"] for item in notification_routes._conditions(services)]

    assert "telegram" not in bell("completed")
    assert "telegram" not in bell("authorized")
    assert "telegram" in bell("logged_out")
    assert "telegram" in bell("failed")


def test_message_intake_api_previews_then_commits_through_the_existing_paths(monkeypatch):
    """贴一段消息的两条接口：预览只读，确认走已有的落地路径。"""

    client, headers = _client(monkeypatch)
    tmdb_id = int(uuid.uuid4().int % 1_000_000_000)
    magnet = (
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        "&dn=%E6%8E%A5%E5%8F%A3%E7%94%B5%E5%BD%B1.2024.2160p.mkv"
    )
    text = f"接口电影 2024 4K\n{magnet}"
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={
                "title": "接口电影", "tmdbId": tmdb_id, "kind": "movie",
                "category": "电影",
            },
        )
        subscription_id = created.json()["id"]
        subscription = next(
            item for item in main.services.db_subscription_repo.fetch_all()
            if item["id"] == subscription_id
        )
        task, _ = main.services.pipeline.store.create_task(subscription, 0, 0)
        store = main.services.pipeline.store
        store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
        store.transition(task["id"], TaskState.WAITING_RESOURCE, "search", "没有资源")

        # 作用域必须由人给出，不回退到全量。
        assert client.post(
            "/api/v1/message/preview", headers=headers,
            json={"text": text, "subscriptionIds": []},
        ).status_code == 400
        assert client.post(
            "/api/v1/message/preview", headers=headers,
            json={"text": text, "subscriptionIds": ["nope"]},
        ).status_code == 404

        preview = client.post(
            "/api/v1/message/preview", headers=headers,
            json={"text": text, "subscriptionIds": [subscription_id]},
        )
        assert preview.status_code == 200
        row = preview.json()["rows"][0]
        assert row["transferType"] == "magnet"
        assert row["matches"][0]["subscriptionId"] == subscription_id

        assert client.post(
            "/api/v1/message/commit", headers=headers,
            json={"text": text, "selections": []},
        ).status_code == 400
        # 链接得来自刚才那段消息，否则访问码无从补起。
        assert client.post(
            "/api/v1/message/commit", headers=headers,
            json={"text": text, "selections": [{
                "url": "magnet:?xt=urn:btih:ffffffffffffffffffffffffffffffffffffffff",
                "subscriptionId": subscription_id, "taskIds": [task["id"]],
            }]},
        ).status_code == 400

        selection = {
            "url": row["url"], "subscriptionId": subscription_id,
            "taskIds": [row["matches"][0]["fills"][0]["taskId"]],
        }
        before = store.get_task(task["id"])["state"]
        for invalid in (
            [{**selection, "action": "scan_share"}],
            [{**selection, "action": "offline_download"}, {**selection, "action": "transfer_share"}],
            [{**selection, "action": "offline_download"}, {**selection, "action": "offline_download"}],
        ):
            assert client.post(
                "/api/v1/message/commit", headers=headers, json={"text": text, "selections": invalid},
            ).status_code == 400
            assert store.get_task(task["id"])["state"] == before

        operation_id = str(uuid.uuid4())
        operation_url = f"/api/v1/message/operations/{operation_id}"
        body = {"text": text, "operationId": operation_id, "selections": [{**selection, "action": "offline_download"}]}
        assert client.get(operation_url, headers=headers).status_code == 404
        commit = client.post("/api/v1/message/commit", headers=headers, json=body)
        assert commit.status_code == 200
        assert commit.json()["attachedTasks"] == [{"taskId": task["id"], "subscriptionId": subscription_id}]
        assert client.get(operation_url, headers=headers).json() == commit.json()
        assert client.post("/api/v1/message/commit", headers=headers, json=body).json() == commit.json()
        assert client.post("/api/v1/message/commit", headers=headers, json={**body, "text": text + "!"}).status_code == 409
        assert store.get_task(task["id"])["state"] == TaskState.PENDING_TRANSFER.value
    finally:
        client.__exit__(None, None, None)


def test_resumable_pack_scan_endpoint_answers_null_when_there_is_nothing(monkeypatch):
    """「上次扫描还剩什么」是一次查询，没有也要明确地说没有。"""

    client, headers = _client(monkeypatch)
    tmdb_id = int(uuid.uuid4().int % 1_000_000_000)
    try:
        assert client.get(
            "/api/v1/subscriptions/nope/pack/scan", headers=headers,
        ).status_code == 404

        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={
                "title": "接续剧", "tmdbId": tmdb_id, "kind": "tv",
                "season": 1, "category": "动漫",
            },
        )
        subscription_id = created.json()["id"]
        answer = client.get(
            f"/api/v1/subscriptions/{subscription_id}/pack/scan", headers=headers,
        )
        assert answer.status_code == 200
        # 从没扫过就是 null，不是空对象——界面靠它决定要不要显示「接着挑」。
        assert answer.json() == {"scan": None}
    finally:
        client.__exit__(None, None, None)


def test_the_alias_read_model_only_carries_who_computed_it_and_whether_it_counts():
    """对照在读模型里只剩两件事：谁算的、算不算数。

    「第 2 季 → TMDB 第 1 季第 53 集起（54 集）」那种落点是词典的内部结构，映射完
    才产生，供翻译时查。界面上一行是一个 TMDB 条目、一个状态、一次点击——落点、
    证据、分了几段都不该传上去让人琢磨。一个季号占好几行时仍然只算一条。

    唯一的例外是 ``reason``，而且**只在没生效时给**：那一行写的是「没能算出映射」，
    人有权知道为什么。生效的行不带它——那又成了请人琢磨词典的内部长相。
    """

    def row(publisher_season, start, tmdb_season, offset, span, source=None,
            applied="2026-09-07T10:00:00"):
        return {
            "id": f"a{start}", "publisher_season": publisher_season,
            "publisher_episode_from": start, "tmdb_season": tmdb_season,
            "episode_offset": offset, "episode_span": span, "state": "active",
            "source": "tmdb_group", "applied_at": applied, "source_tmdb_id": source,
            "evidence_json": '{"reason": "对上了", "label": "剧集组第 3 段"}',
        }

    single = subscription_routes._alias_view([row(3, 1, 1, 106, 59)])
    # 本订阅名下的还带依据；v71 之前写的行证据里没有 basis，按 label 认回来。
    assert single == {
        "publisherSeason": 3, "sourceTmdbId": None, "sourceTitle": None,
        "state": "active", "applied": True, "reason": None,
        "basis": "TMDB 剧集组", "sameAs": [],
    }

    # 没生效的那一行反过来：理由是它在界面上仅有的内容。
    unresolved = subscription_routes._alias_view([row(3, 1, 1, 106, 59, applied=None)])
    assert (unresolved["applied"], unresolved["reason"]) == (False, "对上了")

    # 出处记在哪个同族条目上，界面就把它挂在哪一行底下；名字用来兜底那一行的标题。
    borrowed = subscription_routes._alias_view(
        [row(4, 1, 1, 15, 12, source=326935)], {326935: "斩神 第2季"},
    )
    assert borrowed["sourceTmdbId"] == 326935
    assert borrowed["sourceTitle"] == "斩神 第2季"
    # 同族条目名下的不带依据：出处就是依据。
    assert borrowed["basis"] is None

    # 新写的行证据里带着依据和 sameAs，原样给出去。
    adopted = subscription_routes._alias_view([{
        **row(2, 1, 1, 52, 54),
        "evidence_json": '{"label": "剧集组「分季」第 2 段", '
                         '"basis": "TMDB 剧集组「分季」", "sameAs": [331477]}',
    }])
    assert (adopted["basis"], adopted["sameAs"]) == ("TMDB 剧集组「分季」", [331477])

    # 一个季号占好几行，分组之后是一条对照，不是两条。
    grouped = subscription_routes._alias_groups(
        [row(1, 1, 1, 0, 15), row(1, 16, 2, -15, 15), row(3, 1, 1, 106, 59)]
    )
    assert [len(rows) for rows in grouped] == [2, 1]


def test_a_mapping_reaches_the_catalog_without_a_second_click(monkeypatch):
    """算完就生效，「应用到资源库」那条路由整条删掉了。

    判据给出 ``active`` 的意思正是「没有第二个说得通的方案」，人点「映射到订阅」
    说的正是「按它的编号来」——两句话都已经是结论，再要一次点击等于把它作废，
    而且那一次点击面前根本没有可看的证据。

    剩下的按钮只有「这是错的」，它要连已经生效的一起退回去。
    """

    from current_pipeline import configured_store
    from app.services.season_alias import AliasCandidate, SeasonAliasStore

    unique = int(uuid.uuid4().int % 1_000_000_000)
    client, headers = _client(monkeypatch)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={"title": "一念永恒", "tmdbId": unique, "season": 1, "kind": "tv"},
        )
        subscription_id = created.json()["id"]
        subscription = next(
            item for item in main.services.db_subscription_repo.fetch_all(True)
            if item["id"] == subscription_id
        )
        store = configured_store(main.services.db_conn)
        waiting, _ = store.create_task(dict(subscription), 1, 107)
        store.transition(waiting["id"], TaskState.SEARCHING, "search", "检索")
        store.transition(waiting["id"], TaskState.WAITING_RESOURCE, "search", "等资源")
        stuck, _ = store.create_task(dict(subscription), 1, 108)
        store.transition(stuck["id"], TaskState.SEARCHING, "search", "检索")
        store.transition(stuck["id"], TaskState.FAILED, "search", "转存失败")

        alias_store = SeasonAliasStore(main.services.db_conn)
        for publisher_season, offset, span in ((3, 106, 59), (4, 165, 35)):
            alias_store.record(unique, publisher_season, {
                "candidate": AliasCandidate.plain(1, offset, span, "剧集组"),
                "state": "active", "reason": "逐条对上", "matches": [], "alternatives": [],
            }, applied_by="user")
        # 记下来就生效了，中间没有任何一次点击。
        assert all(row["applied_at"] for row in alias_store.list_for(unique))
        # 那条路由已经不在了：整条删掉，不是留个 404 的壳。
        assert not any(
            "episode-mapping" in getattr(route, "path", "")
            and route.path.endswith("/apply")
            for route in main.app.routes
        )

        # 读模型：生效的行不给理由，那又成了请人琢磨词典的内部长相。
        rows = client.get(
            f"/api/v1/subscriptions/{subscription_id}/season-aliases"
        ).json()["aliases"]
        assert [row["applied"] for row in rows] == [True, True]
        assert [row["reason"] for row in rows] == [None, None]

        # 算不准的那一行反过来：它是失败结论，人有权知道为什么。
        alias_store.record(unique, 5, {
            "candidate": AliasCandidate.plain(1, 200, 20, "剧集组"),
            "state": "pending", "reason": "另一个方案也只差 3 天",
            "matches": [], "alternatives": [],
        }, applied_by="user")
        unresolved = next(
            row for row in client.get(
                f"/api/v1/subscriptions/{subscription_id}/season-aliases"
            ).json()["aliases"] if row["publisherSeason"] == 5
        )
        assert unresolved["applied"] is False
        assert unresolved["reason"] == "另一个方案也只差 3 天"

        # 分集卡片上只有 S01E107，可这部剧的资源全按 S03E01 命名——两个号都得
        # 在读模型里，界面才写得出「资源里写作 S03E01」。
        episodes = client.get(
            f"/api/v1/subscriptions/{subscription_id}"
        ).json()["episodes"]
        translated = next(
            row for row in episodes
            if row["season"] == 1 and row["episode"] == 107
        )
        assert translated["aliases"] == [{"season": 3, "episode": 1}]

        # 推翻要连已生效的一起退回去，整个条目一次。
        rejected = client.post(
            f"/api/v1/subscriptions/{subscription_id}/episode-mapping/{unique}/reject",
            headers=headers,
        )
        assert rejected.status_code == 200
        assert rejected.json()["rejectedCount"] == 3
        assert all(row["state"] == "rejected" for row in alias_store.list_for(unique))
        # ``waiting_resource`` 的任务照旧只由对账循环推进；``failed`` 的一条不动。
        assert store.get_task(stuck["id"])["state"] == TaskState.FAILED.value
    finally:
        client.__exit__(None, None, None)


def test_pasting_a_sibling_keeps_its_poster_and_season_shape(monkeypatch):
    """手工粘号这条路本来就拉了 ``media_details``，海报和季集结构白给，别丢。

    「映射到订阅」接着就能点：它和「重新探测」共用一个 kind，换了 ``mode`` 才不会
    互相顶掉。
    """

    unique = int(uuid.uuid4().int % 1_000_000_000)
    monkeypatch.setattr(main.services, "tmdb_client", SimpleNamespace(
        search_tv=AsyncMock(return_value=[]),
        search_movie=AsyncMock(return_value=[]),
        media_details=AsyncMock(return_value={
            "id": unique + 1, "title": "一念永恒", "originalTitle": None,
            "releaseDate": "2020-08-12", "posterPath": "/one.jpg",
            "seasons": [
                {"season": 1, "episodeCount": 52}, {"season": 2, "episodeCount": 54},
            ],
        }),
    ))
    client, headers = _client(monkeypatch)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={"title": "一念永恒", "tmdbId": unique, "season": 1, "kind": "tv"},
        )
        subscription_id = created.json()["id"]
        added = client.post(
            f"/api/v1/subscriptions/{subscription_id}/tmdb-siblings",
            headers=headers, json={"tmdbId": unique + 1},
        )
        assert added.status_code == 200
        entry = added.json()["siblings"][0]
        assert entry["seasons"] == [
            {"season": 1, "episodeCount": 52}, {"season": 2, "episodeCount": 54},
        ]
        assert entry["seasonCount"] == 2
        # 海报一律过 ``public_poster_url`` 的白名单。
        assert entry["posterURL"] == "https://image.tmdb.org/t/p/w342/one.jpg"

        mapped = client.post(
            f"/api/v1/subscriptions/{subscription_id}/tmdb-siblings/{unique + 1}/map",
            headers=headers,
        )
        assert mapped.status_code == 202
        probe = client.get(
            f"/api/v1/subscriptions/{subscription_id}/season-aliases"
        ).json()["probe"]
        assert probe["jobId"] == mapped.json()["jobId"]

        # 作业还没跑，这个条目底下一条对照都没有，推翻是 404。
        assert client.post(
            f"/api/v1/subscriptions/{subscription_id}/episode-mapping/{unique + 1}/reject",
            headers=headers,
        ).status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_a_tmdb_id_that_does_not_exist_is_a_400_not_a_500(monkeypatch):
    """手工粘号是这功能的主路，粘错一位得给句人话。

    换了主名的兄弟（《斩神 第2季》之于《斩神之凡尘神域》）按订阅标题搜不出来，
    只能人工粘 TMDB ID。``media_details`` 一路 ``raise_for_status``，从前查不到
    就直接 500，而它抛的 ``HTTPStatusError`` 字符串里带着完整请求 URL——
    ``api_key=`` 就在里面，**绝不能原样回给前端**。
    """
    unique = int(uuid.uuid4().int % 1_000_000_000)
    request = httpx.Request(
        "GET", f"https://api.themoviedb.org/3/tv/{unique + 1}?api_key=leakedkey"
    )
    monkeypatch.setattr(main.services, "tmdb_client", SimpleNamespace(
        search_tv=AsyncMock(return_value=[]),
        search_movie=AsyncMock(return_value=[]),
        media_details=AsyncMock(side_effect=httpx.HTTPStatusError(
            f"Client error '404 Not Found' for url '{request.url}'",
            request=request,
            response=httpx.Response(404, request=request),
        )),
    ))
    client, headers = _client(monkeypatch)
    try:
        created = client.post(
            "/api/v1/subscriptions",
            headers=headers,
            json={"title": "粘错号的订阅", "tmdbId": unique, "season": 1, "kind": "tv"},
        )
        assert created.status_code == 200
        subscription_id = created.json()["id"]

        refused = client.post(
            f"/api/v1/subscriptions/{subscription_id}/tmdb-siblings",
            headers=headers, json={"tmdbId": unique + 1},
        )
        assert refused.status_code == 400
        assert refused.json()["detail"] == "TMDB 上查不到这个剧集 ID"
        assert "leakedkey" not in refused.text
        # 名单没被写进一条空壳。
        listed = client.get(f"/api/v1/subscriptions/{subscription_id}/tmdb-siblings")
        assert listed.json()["siblings"] == []
    finally:
        client.__exit__(None, None, None)


def test_the_telegram_row_follows_the_live_service_not_the_boot_snapshot(monkeypatch):
    """代理断一会儿又回来，这一行得跟着回来。

    它以前读的是 ``AppServices`` 上一份开机时抄下的副本，全进程只在 ``bootstrap``
    里写过一次。生产上就撞见过：容器起来时代理没通，之后每次同步前的 ``restore``
    都成功了，面板上那句红字还挂了将近一小时——而前端每 15 秒就问了一次。
    """

    client, _ = _client(monkeypatch)
    try:
        source = main.services.telegram_source
        source.restore_error = "无法连接 Telegram，请检查系统设置中的代理地址"
        component = client.get("/api/v1/system/status").json()["components"]["telegram"]
        assert component["ready"] is False
        assert component["lastError"] == "无法连接 Telegram，请检查系统设置中的代理地址"

        # 代理回来了：``restore`` 开头就把它清成 None，面板下一轮就该是好的。
        source.restore_error = None
        component = client.get("/api/v1/system/status").json()["components"]["telegram"]
        assert component["ready"] is True
        assert component["lastError"] is None
    finally:
        client.__exit__(None, None, None)


def test_subscription_detail_does_not_overlay_waiting_task_on_unknown_or_future_schedule(monkeypatch):
    from app.episode_store import EpisodeCache
    client, _ = _client(monkeypatch)
    engine = main.services.pipeline
    sub = {'id': str(uuid.uuid4()), 'title': '排期保护' + unique_token(), 'tmdb_id': 989123,
           'kind': 'tv', 'enabled': True, 'season': 1, 'first_air_date': '2020-01-01'}
    try:
        engine.subscription_repo.add(sub)
        cache = EpisodeCache(engine.conn)
        cache.record_series_status(989123, "Ended")
        cache.replace_tmdb_episodes(989123, [
            {'season': 1, 'episode': 100, 'air_date': '2099-01-01', 'aired': True},
            {'season': 1, 'episode': 101, 'air_date': None, 'aired': True},
        ])
        ids = []
        for episode in (100, 101, 102):
            task, _ = engine.store.create_task(sub, 1, episode)
            engine.store.set_fields(task['id'], state='waiting_resource')
            ids.append(task['id'])
        with engine.conn:
            engine.conn.execute('DELETE FROM tmdb_episode_cache WHERE tmdb_id=989123 AND episode=102')
        response = client.get('/api/v1/subscriptions/' + sub['id'])
        assert response.status_code == 200
        rows = {row['episode']: row for row in response.json()['episodes']}
        listed = next(item for item in client.get('/api/v1/subscriptions').json() if item['id'] == sub['id'])
        assert listed['status'] == response.json()['status'] == 'current_complete'
        assert listed['missingCount'] == 0
        assert rows[100]['status'] == 'not_aired' and rows[100]['airState'] == 'scheduled'
        assert rows[101]['status'] == rows[102]['status'] == 'air_date_unknown'
        for row in rows.values():
            assert row['pipelineState'] == 'waiting_resource' and row['inventoryState'] == 'missing'
            assert row['taskId'] in ids and not row['aired']
            assert not any(row[key] for key in ('canRetry', 'canResearch', 'canSelectCandidate'))
        with engine.conn:
            engine.conn.execute("UPDATE tmdb_episode_cache SET air_date='2020-01-01' WHERE tmdb_id=989123 AND episode=100")
        listed = next(item for item in client.get('/api/v1/subscriptions').json() if item['id'] == sub['id'])
        assert listed['status'] == client.get('/api/v1/subscriptions/' + sub['id']).json()['status'] == 'partial'
        assert listed['missingCount'] == 1
    finally:
        client.__exit__(None, None, None)

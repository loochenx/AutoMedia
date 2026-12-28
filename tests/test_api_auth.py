import collections
from unittest.mock import AsyncMock
import re
import uuid

import httpx
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient

import app.main as main
import app.routes.integrations as integrations_routes
from app.config import AppConfig, CredentialStore
from app.domain import TaskState, resource_share_hash
from app.runtime import AppServices
from app.services.strm import sign


def authenticated_client(monkeypatch):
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
    engine.config.localMediaRoot = str(Path(tempfile.mkdtemp(prefix="automedia-api-media-")).resolve() / "media")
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
    login = client.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"})
    assert login.status_code == 200
    return client, login.json()["csrfToken"]


def test_public_health_and_protected_management_api(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    async def no_redirect_server():
        return None
    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    with TestClient(main.app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        directives = {part.strip() for part in health.headers["content-security-policy"].split(";")}
        assert {"default-src 'self'", "script-src 'self'"} <= directives
        assert health.headers["x-content-type-options"] == "nosniff"
        assert client.get("/api/v1/settings").status_code == 401
        assert client.get("/api/v1/tasks/unknown/prior-file-preflight").status_code == 401
        assert client.post("/api/v1/tasks/unknown/confirm-prior-file").status_code == 401
        assert client.post("/api/v1/auth/login", json={"username": "automedia", "password": "wrong-password"}).status_code == 401


def test_every_management_route_is_protected(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    async def no_redirect_server():
        return None
    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    public_auth_paths = {"/api/v1/auth/login", "/api/v1/auth/session"}
    with TestClient(main.app) as client:
        checked = 0
        pending = list(main.app.routes)
        while pending:
            route = pending.pop(0)
            nested = getattr(route, "routes", None)
            original_router = getattr(route, "original_router", None)
            if original_router is not None:
                nested = original_router.routes
            if nested:
                pending.extend(nested)
            path_template = getattr(route, "path", "")
            if not path_template.startswith("/api/v1/") or path_template in public_auth_paths:
                continue
            path = re.sub(r"\{[^}]+\}", "test-id", path_template)
            for method in getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}:
                response = client.request(method, path)
                assert response.status_code == 401, f"{method} {path_template} 未受鉴权保护"
                checked += 1
        assert checked >= 30


def test_csrf_required_and_logout_clears_session(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    try:
        assert client.post("/api/v1/auth/logout").status_code == 403
        assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/v1/settings").status_code == 401
    finally:
        client.__exit__(None, None, None)


def test_episode_identity_commands_require_management_csrf(monkeypatch):
    client,csrf=authenticated_client(monkeypatch)
    try:
        base=f'/api/v1/episode-identities/associations/{uuid.uuid4()}'
        assert client.put(base,json={}).status_code==403
        assert client.put(base+'/withdraw',json={'expectedRevision':1}).status_code==403
        assert client.post('/api/v1/episode-identities/229192/sync').status_code==403
        # The authenticated request reaches validation, without executing any
        # command or creating an association on the runtime's database.
        assert client.put(base,json={},headers={'X-CSRF-Token':csrf}).status_code==422
    finally:
        client.__exit__(None,None,None)


def test_retired_size_maintenance_still_requires_management_csrf(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    try:
        base = '/api/v1/assets/roots/fixture-root/video-size-maintenance'
        for method, url, payload in (
            (client.put, base, {'enabled': True, 'autoPublish': True}),
            (client.post, base + '/run', {'renewAll': True}),
        ):
            assert method(url, json=payload).status_code == 403
            assert method(url, json=payload, headers={'X-CSRF-Token': 'incorrect-token'}).status_code == 403
            response = method(url, json=payload, headers={'X-CSRF-Token': csrf})
            assert response.status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_secret_fields_are_redacted(monkeypatch):
    main.services.db_cloud_repo.add({"id": "drive-secret-test", "name": "Secret Drive", "kind": "pan115", "is_default": True, "configs": {"cookie": "UID=secret-cookie", "token": "secret-token"}})

    CredentialStore.set("tmdb.api_key", "secret-tmdb-key")
    CredentialStore.set("telegram.bot.token", "secret-telegram-token")
    CredentialStore.set("telegram.user.api_id", "123456")
    CredentialStore.set("telegram.user.api_hash", "secret-telegram-api-hash")
    CredentialStore.set("drivemby.access_token", "secret-drivemby-token")
    CredentialStore.set("drivemby.user_id", "secret-drivemby-user")
    client, _ = authenticated_client(monkeypatch)
    try:
        drives = client.get("/api/v1/drives")
        servers = client.get("/api/v1/servers")
        settings = client.get("/api/v1/settings")
        combined = drives.text + servers.text + settings.text
        assert drives.status_code == settings.status_code == 200
        assert servers.status_code == 404
        for secret in ["secret-cookie", "secret-token", "secret-api-key", "secret-tmdb-key", "secret-telegram-token", "123456", "secret-telegram-api-hash", "secret-drivemby-token", "secret-drivemby-user"]:
            assert secret not in combined
        assert settings.json()["tmdbAPIKeyConfigured"] is True
        assert settings.json()["tgBotTokenConfigured"] is True
        assert settings.json()["telegramUserAPIConfigured"] is True
        assert "drivembyConnectionConfigured" not in settings.json()
    finally:
        client.__exit__(None, None, None)


def test_sensitive_exception_is_not_returned_or_logged(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    main.log_buffer_handler.buffer.clear()
    leaked = "Cookie: UID=secret-uid; token=secret-token"
    monkeypatch.setattr(
        integrations_routes.Pan115QRLogin,
        "exchange_cookie",
        AsyncMock(side_effect=RuntimeError(leaked)),
    )
    try:
        response = client.post(
            "/api/v1/drives/115/qrcode/cookie?uid=test&time=1&sign=test",
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 500
        combined = response.text + str(list(main.log_buffer_handler.buffer))
        assert "secret-uid" not in combined
        assert "secret-token" not in combined
    finally:
        client.__exit__(None, None, None)


def test_qr_exchange_persists_drive_without_returning_cookie(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    cookie = "UID=server-only; CID=cid; SEID=seid"
    monkeypatch.setattr(
        integrations_routes.Pan115QRLogin,
        "exchange_cookie",
        AsyncMock(return_value={"status": "success", "cookie": cookie, "loginApp": "web"}),
    )
    try:
        created = client.post(
            "/api/v1/drives/115/qrcode/cookie",
            headers={"X-CSRF-Token": csrf},
            json={"name": "扫码账号", "app": "macos", "uid": "u", "time": 1, "sign": "s"},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["drive"]["name"] == "扫码账号"
        assert body["drive"]["loginApp"] == "mac"
        assert cookie not in created.text
        drive_id = body["drive"]["id"]
        stored = next(item for item in main.services.db_cloud_repo.fetch_all() if item["id"] == drive_id)
        assert stored["configs"]["cookie"] == cookie
        assert stored["configs"]["credentialSource"] == "qr"

        updated = client.post(
            "/api/v1/drives/115/qrcode/cookie",
            headers={"X-CSRF-Token": csrf},
            json={"driveId": drive_id, "app": "tv", "uid": "u2", "time": 2, "sign": "s2"},
        )
        assert updated.status_code == 200
        assert updated.json()["drive"]["id"] == drive_id
        assert updated.json()["drive"]["loginApp"] == "tv"
        assert "server-only" not in updated.text
    finally:
        client.__exit__(None, None, None)


def test_manual_pan115_cookie_write_is_rejected(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    drive_id = "manual-cookie-rejected"
    main.services.db_cloud_repo.add({
        "id": drive_id,
        "name": "已有账号",
        "kind": "pan115",
        "configs": {"cookie": "UID=old"},
        "is_default": True,
    })
    try:
        created = client.post(
            "/api/v1/drives",
            headers={"X-CSRF-Token": csrf},
            json={"name": "新账号", "kind": "pan115", "pan115": {"cookie": "UID=manual"}},
        )
        assert created.status_code == 400
        updated = client.put(
            f"/api/v1/drives/{drive_id}",
            headers={"X-CSRF-Token": csrf},
            json={"cookie": "UID=manual"},
        )
        assert updated.status_code == 400
        assert "扫码" in updated.json()["detail"]
    finally:
        client.__exit__(None, None, None)


def test_resource_library_api_displays_access_code_and_enqueues_checks(monkeypatch):
    share_code = f"resource-api-{uuid.uuid4()}"
    url = f"https://115.com/s/{share_code}"
    resource_id, origin_id = main.services.pipeline.resources.ingest(
        "telegram", "资源接口安全测试", url,
        source_key=f"telegram:{share_code}", source_name="测试频道",
        access_code="8642", source_url="https://t.me/example/8",
    )
    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    created_jobs = []
    try:
        listing = client.get("/api/v1/resources", params={"query": share_code})
        detail = client.get(f"/api/v1/resources/{resource_id}")
        assert listing.status_code == detail.status_code == 200
        assert listing.json()["total"] == 1
        assert listing.json()["items"][0]["accessCode"] == "8642"
        assert "password=8642" in listing.json()["items"][0]["shareURLWithAccess"]
        assert detail.json()["accessCode"] == "8642"
        assert "password=8642" in detail.json()["shareURLWithAccess"]
        assert detail.json()["origins"][0]["accessCodeConfigured"] is True
        assert detail.json()["origins"][0]["accessCode"] == "8642"
        assert client.post(
            f"/api/v1/resources/{resource_id}/origins/{origin_id}/reveal-access",
            headers=headers,
        ).status_code == 404

        ordinary = client.post(
            "/api/v1/resources/check", headers=headers,
            json={"resourceIds": [resource_id], "force": False},
        )
        assert ordinary.status_code == 202
        created_jobs.append(ordinary.json()["jobId"])

        main.services.pipeline.resources.mark_share_invalid(
            resource_share_hash(url), "share_expired", "分享已过期"
        )
        recheck = client.post(
            "/api/v1/resources/recheck-permanent", headers=headers,
            json={"resourceIds": [resource_id]},
        )
        assert recheck.status_code == 202
        created_jobs.append(recheck.json()["jobId"])
    finally:
        client.__exit__(None, None, None)
        with main.services.db_conn:
            for job_id in created_jobs:
                main.services.db_conn.execute(
                    "DELETE FROM job_run WHERE id = ?", (job_id,)
                )
            main.services.db_conn.execute(
                "DELETE FROM resource_item WHERE id = ?", (resource_id,)
            )




def test_target_dir_persists_and_blank_secrets_are_preserved(monkeypatch):
    CredentialStore.set("tmdb.api_key", "keep-tmdb")
    CredentialStore.set("telegram.bot.token", "keep-telegram")
    # Patch the class, not main.services: that is a ServiceProxy, so an
    # attribute set on it shadows the live AppServices for the rest of the
    # session — monkeypatch's undo puts a dead instance's bound method back
    # on the proxy, and every later reload_config() then updates an object
    # nobody reads.
    monkeypatch.setattr(
        AppServices, "reload_config", lambda self: setattr(self, "config", AppConfig.load())
    )
    client, csrf = authenticated_client(monkeypatch)
    try:
        response = client.post("/api/v1/settings", headers={"X-CSRF-Token": csrf}, json={"redirectBaseURL": "https://media.example.com", "pansouAPIAddress": None, "monitoredTgChannels": None, "strReplaceRules": [], "httpProxy": None, "tempDir": "/incoming", "targetDir": "/custom-media", "enableTgNotify": True, "tmdbAPIKey": "", "tgBotToken": "", "tgChatId": "123"})
        assert response.status_code == 200
        assert client.get("/api/v1/settings").json()["targetDir"] == "/custom-media"
        assert CredentialStore.get("tmdb.api_key") == "keep-tmdb"
        assert CredentialStore.get("telegram.bot.token") == "keep-telegram"

        cleared = client.post("/api/v1/settings", headers={"X-CSRF-Token": csrf}, json={"redirectBaseURL": "https://media.example.com", "strReplaceRules": [], "targetDir": "/custom-media", "clearTMDBAPIKey": True, "clearTgBotToken": True})
        assert cleared.status_code == 200
        assert CredentialStore.get("tmdb.api_key") is None
        assert CredentialStore.get("telegram.bot.token") is None
    finally:
        client.__exit__(None, None, None)


def test_subscription_preferences_pause_batch_retry_and_cancel(monkeypatch):
    subscription_id = f"sub-p1-{uuid.uuid4()}"
    subscription = {
        "id": subscription_id,
        "title": "P1 测试剧集",
        "tmdb_id": 990001,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "剧集",
    }
    main.services.db_subscription_repo.add(subscription)
    failed_task, _ = main.services.pipeline.store.create_task(subscription, 1, 1)
    cancel_task, _ = main.services.pipeline.store.create_task(subscription, 1, 2)
    main.services.pipeline.store.transition(failed_task["id"], TaskState.SEARCHING, "search", "搜索")
    main.services.pipeline.store.fail(
        failed_task["id"], "search", "temporary", "临时失败", True,
        TaskState.PENDING_SEARCH,
    )
    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    try:
        updated = client.put(
            f"/api/v1/subscriptions/{subscription_id}",
            headers=headers,
            json={"enabled": False, "resolution": "4K", "quality": "Dolby Vision,HEVC"},
        )
        assert updated.status_code == 200
        item = next(row for row in client.get("/api/v1/subscriptions").json() if row["id"] == subscription_id)
        assert item["enabled"] is False
        assert item["resolution"] == "4K"
        assert item["quality"] == "Dolby Vision,HEVC"

        batch = client.post(
            "/api/v1/tasks/batch-retry",
            headers=headers,
            json={"taskIds": [failed_task["id"]]},
        )
        assert batch.status_code == 202
        assert batch.json()["state"] == "queued"
        assert batch.json()["jobId"]

        cancelled = client.post(
            f"/api/v1/tasks/{cancel_task['id']}/cancel", headers=headers
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "cancelled"
    finally:
        client.__exit__(None, None, None)
        main.services.db_subscription_repo.delete(subscription_id)


def test_unified_jobs_api_summary_dedupe_retry_and_cancel(monkeypatch):
    target = f"api-test-{uuid.uuid4()}"
    first = main.services.jobs.store.enqueue(
        module="system", kind="api_test", title="API 测试作业",
        source="manual", target_type="test", target_id=target,
        priority=20, progress_total=2, progress_unit="项",
    )
    second = main.services.jobs.store.enqueue(
        module="system", kind="api_test", title="API 测试作业",
        source="manual", target_type="test", target_id=target,
        priority=20, progress_total=2, progress_unit="项",
    )
    assert second["deduplicated"] is True
    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    try:
        summary = client.get("/api/v1/jobs/summary")
        listing = client.get("/api/v1/jobs?module=system&limit=200")
        functional_listing = client.get("/api/v1/jobs?function=system&limit=200")
        detail = client.get(f"/api/v1/jobs/job:{first['job']['id']}")
        tracked = client.get(
            "/api/v1/jobs/track",
            params=[
                ("ids", f"job:{first['job']['id']}"),
                ("ids", "media:not-found"),
            ],
        )
        assert summary.status_code == listing.status_code == functional_listing.status_code == detail.status_code == tracked.status_code == 200
        assert summary.json()["modules"]["system"]["queued"] >= 1
        assert summary.json()["functions"]["system"]["queued"] >= 1
        assert any(row["id"] == f"job:{first['job']['id']}" for row in listing.json()["items"])
        assert any(row["id"] == f"job:{first['job']['id']}" for row in functional_listing.json()["items"])
        assert detail.json()["events"][0]["toState"] == "queued"
        assert tracked.json()["items"][0]["id"] == f"job:{first['job']['id']}"
        assert tracked.json()["missingIds"] == ["media:not-found"]
        assert "events" not in tracked.json()["items"][0]
        too_many = client.get(
            "/api/v1/jobs/track",
            params=[("ids", f"media:{index}") for index in range(21)],
        )
        assert too_many.status_code == 400

        cancelled = client.post(
            f"/api/v1/jobs/job:{first['job']['id']}/cancel", headers=headers
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "cancelled"

        failed = main.services.jobs.store.enqueue(
            module="system", kind="api_test_failed", title="失败测试作业",
            source="manual", target_type="test", target_id=target,
            priority=20,
        )["job"]
        main.services.jobs.store.finish(
            failed["id"], "failed", "测试失败", failure_code="test"
        )
        retried = client.post(
            f"/api/v1/jobs/job:{failed['id']}/retry", headers=headers
        )
        assert retried.status_code == 200
        assert retried.json()["state"] == "queued"

        assert client.post("/api/v1/jobs/clear-completed").status_code == 403
        cleared = client.post("/api/v1/jobs/clear-completed", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["deletedJobs"] >= 1
        assert client.get(f"/api/v1/jobs/job:{first['job']['id']}").status_code == 404
        assert client.get(f"/api/v1/jobs/job:{failed['id']}").status_code == 200

        # 清空已完成刻意绕开失败记录，所以失败作业要另有一个出口。
        main.services.jobs.store.finish(
            failed["id"], "failed", "再次失败", failure_code="test"
        )
        assert client.post("/api/v1/jobs/clear-failed").status_code == 403
        purged = client.post("/api/v1/jobs/clear-failed", headers=headers)
        assert purged.status_code == 200
        assert purged.json()["deletedJobs"] >= 1
        assert client.get(f"/api/v1/jobs/job:{failed['id']}").status_code == 404
    finally:
        client.__exit__(None, None, None)
        with main.services.db_conn:
            main.services.db_conn.execute(
                "DELETE FROM job_run WHERE target_id = ?", (target,)
            )


def test_media_task_commands_include_tracker_job_id(monkeypatch):
    task_id = f"tracker-{uuid.uuid4()}"
    monkeypatch.setattr(
        main.services.api_pipeline,
        "retry_task",
        lambda received: {"id": received, "state": "pending_search"},
    )
    monkeypatch.setattr(
        main.services.api_pipeline.store,
        "select_candidate",
        lambda received, candidate_id, force, *, confirm_reviewed_numbering: {
            "id": received,
            "state": "pending_transfer",
            "selected_candidate_id": candidate_id,
            "forced_candidate_id": candidate_id if force or confirm_reviewed_numbering else None,
        },
    )
    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    try:
        retried = client.post(
            f"/api/v1/tasks/{task_id}/retry", headers=headers
        )
        selected = client.post(
            f"/api/v1/tasks/{task_id}/select-candidate",
            headers=headers,
            json={"candidateId": "candidate-1", "force": False},
        )
        reviewed = client.post(
            f"/api/v1/tasks/{task_id}/select-candidate",
            headers=headers,
            json={"candidateId": "candidate-2", "confirmReviewedNumbering": True},
        )
        assert retried.status_code == selected.status_code == reviewed.status_code == 200
        assert selected.json().get("forcedCandidateId") is None
        assert reviewed.json()["forcedCandidateId"] == "candidate-2"
        assert reviewed.json()["jobId"] == f"media:{task_id}"
        assert retried.json()["jobId"] == f"media:{task_id}"
        assert selected.json()["jobId"] == f"media:{task_id}"
    finally:
        client.__exit__(None, None, None)


def test_public_redirect_resolves_with_the_players_user_agent(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    monkeypatch.setattr(main.services.initialize(), "http_proxy", "http://proxy.invalid:6152")

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    seen = {}

    class RecordingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            seen.update(pickcode=pickcode, path=path, user_agent=user_agent)
            return "https://cdn.invalid/x.mkv"

    main.services.db_cloud_repo.add({
        "id": "drive-redirect-ua", "name": "Redirect Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    def drive_client(_drive, _configs, proxy):
        seen["proxy"] = proxy
        return RecordingDrive()

    monkeypatch.setattr(main, "make_drive_client", drive_client)

    with TestClient(main.app) as client:
        response = client.request(
            "HEAD",
            "/redirect",
            params={
                "path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-ua",
                "sig": sign("/a.mkv", "pc", "drive-redirect-ua"),
            },
            headers={"User-Agent": "Lavf/60.16.100"}, follow_redirects=False,
        )

    # 播放器打开远程 .strm 前会先发 HEAD 探测，返回 405 会让 Emby 直接判定不可播。
    assert response.status_code == 307
    assert response.headers["location"] == "https://cdn.invalid/x.mkv"
    # 115 把直链绑定在请求时的 UA 上，所以必须是播放器的 UA，不是本服务的。
    assert seen == {"pickcode": "pc", "path": "/a.mkv", "user_agent": "Lavf/60.16.100", "proxy": None}


def test_public_redirect_rejects_an_unsigned_or_tampered_request(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    calls = []

    class RecordingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            calls.append(pickcode)
            return "https://cdn.invalid/x.mkv"

    main.services.db_cloud_repo.add({
        "id": "drive-redirect-sig", "name": "Redirect Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_args, **_kwargs: RecordingDrive())
    valid = sign("/a.mkv", "pc", "drive-redirect-sig")
    # One flipped character, and it has to be a character that is not already
    # there: the last position of a 43-char base64url digest carries 16 possible
    # values, so a hard-coded replacement reproduces the *valid* signature one
    # run in sixteen — and then this test asserts a redirect it just authorised.
    tampered = valid[:-1] + ("A" if valid[-1] != "A" else "E")
    variants = [
        {"path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-sig"},
        {"path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-sig", "sig": tampered},
        {"path": "/secret.mkv", "pickcode": "pc", "driveId": "drive-redirect-sig", "sig": valid},
        {"path": "/a.mkv", "pickcode": "pc", "driveId": "other-drive", "sig": valid},
    ]

    with TestClient(main.app) as client:
        for params in variants:
            response = client.get("/redirect", params=params, follow_redirects=False)
            assert response.status_code == 403, params

    # 校验必须发生在取直链之前，伪造请求不该消耗 115 的配额。
    assert calls == []


def test_public_redirect_rate_limit_bounds_its_client_map(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    resolve = AsyncMock(return_value=JSONResponse({"ok": True}))
    monkeypatch.setattr(main, "resolve_redirect", resolve)

    with TestClient(main.app) as client:
        for _ in range(main._REDIRECT_LIMIT):
            assert client.get("/redirect", params={"path": "/a.mkv"}).status_code == 200
        blocked = client.get("/redirect", params={"path": "/a.mkv"})
        assert blocked.status_code == 429
        assert blocked.headers["Retry-After"] == "60"

    # One entry per source address, and idle addresses are evicted rather than
    # accumulating on a public endpoint.
    assert len(main._redirect_hits) == 1
    # A full window past the last hit, plus a second: landing exactly on the
    # boundary makes the result depend on where the monotonic clock happens to
    # be, because `last + 60.0 - last` is not always 60.0.
    main._evict_idle_redirect_clients(
        next(iter(main._redirect_hits.values()))[-1] + main._REDIRECT_WINDOW_SECONDS + 1
    )
    assert main._redirect_hits == {}


def test_redirect_client_map_stays_bounded_without_denying_new_clients(monkeypatch):
    monkeypatch.setattr(main, "_redirect_hits", {})
    monkeypatch.setattr(main, "_REDIRECT_CLIENT_LIMIT", 8)
    now = 1_000.0
    for index in range(main._REDIRECT_CLIENT_LIMIT):
        # All active within the window, so the idle sweep cannot free anything.
        main._redirect_hits[f"10.0.0.{index}"] = collections.deque([now + index])

    main._evict_idle_redirect_clients(now + main._REDIRECT_CLIENT_LIMIT)

    assert len(main._redirect_hits) < main._REDIRECT_CLIENT_LIMIT
    # The least recently seen client is the one that was dropped.
    assert "10.0.0.0" not in main._redirect_hits
    assert f"10.0.0.{main._REDIRECT_CLIENT_LIMIT - 1}" in main._redirect_hits


def _relay_drive(monkeypatch, drive_id, seen):
    class RecordingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            seen.append(user_agent)
            return "https://cdn.invalid/x.mkv"

    main.services.db_cloud_repo.add({
        "id": drive_id, "name": "Redirect Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_a, **_k: RecordingDrive())


def test_public_redirect_relays_the_stream_when_the_caller_sends_no_user_agent(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    seen: list = []
    _relay_drive(monkeypatch, "drive-redirect-relay", seen)

    relayed = {}

    async def fake_stream(url, headers):
        relayed["url"] = url
        relayed["range"] = headers.get("range")
        return Response(b"payload", status_code=206,
                        headers={"content-range": "bytes 0-6/7"})

    monkeypatch.setattr(main.playback_proxy, "stream", fake_stream)

    with TestClient(main.app) as client:
        response = client.get(
            "/redirect",
            params={
                "path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-relay",
                "sig": sign("/a.mkv", "pc", "drive-redirect-relay"),
            },
            # Emby fetches a remote .strm server-side without any User-Agent.
            headers={"User-Agent": "", "Range": "bytes=0-6"},
            follow_redirects=False,
        )

    assert response.status_code == 206
    assert response.content == b"payload"
    assert relayed == {"url": "https://cdn.invalid/x.mkv", "range": "bytes=0-6"}
    # 115 绑定 UA，空 UA 永远取不到流；转发端必须用我们自己的 UA 去要直链。
    assert seen == [main.playback_proxy.PROXY_USER_AGENT]


def test_public_redirect_answers_an_agentless_head_without_opening_a_stream(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    _relay_drive(monkeypatch, "drive-redirect-head", [])

    async def fail_stream(url, headers):  # pragma: no cover - must not run
        raise AssertionError("HEAD 不该打开流")

    async def fake_probe(url, headers):
        return Response(status_code=200, headers={"content-length": "7"})

    monkeypatch.setattr(main.playback_proxy, "stream", fail_stream)
    monkeypatch.setattr(main.playback_proxy, "probe", fake_probe)

    with TestClient(main.app) as client:
        response = client.request(
            "HEAD", "/redirect",
            params={
                "path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-head",
                "sig": sign("/a.mkv", "pc", "drive-redirect-head"),
            },
            headers={"User-Agent": ""}, follow_redirects=False,
        )

    assert response.status_code == 200
    assert response.headers["content-length"] == "7"


def _emby_stack(monkeypatch, resolved):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    async def fake_resolve(request, item_id, route):
        resolved.append((request.method, request.url.path, item_id, route))
        return JSONResponse({"intercepted": True})

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})
    monkeypatch.setattr(main, "resolve_emby_stream", fake_resolve)






def test_public_redirect_answers_404_for_a_file_115_says_is_gone(monkeypatch):
    """115 说文件没了，播放器该收到 404 而不是 502。

    502 在播放器看来是临时故障：它会隔一会儿再来撞同一个 pickcode，一个已经
    删掉的文件能把这套动作重复到用户自己发现为止。404 才是让它停下来、去刷新
    媒体库的那个答案。同时，502 的日志行里不能出现整条 URL——query 带 pickcode。
    """
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})

    class GoneDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            raise main.Pan115FileGoneError()

    main.services.db_cloud_repo.add({
        "id": "drive-redirect-gone", "name": "Gone Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_args, **_kwargs: GoneDrive())

    with TestClient(main.app) as client:
        response = client.get(
            "/redirect",
            params={
                "path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-gone",
                "sig": sign("/a.mkv", "pc", "drive-redirect-gone"),
            },
            headers={"User-Agent": "Lavf/60.16.100"}, follow_redirects=False,
        )

    assert response.status_code == 404
    assert "已不存在" in response.json()["detail"]


def test_public_redirect_keeps_the_provider_url_out_of_its_error_log(monkeypatch, caplog):
    """取链失败时落进日志的是端点，不是带 query 的整条 URL。"""
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    monkeypatch.setattr(main, "_redirect_hits", {})

    class FailingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            request = httpx.Request(
                "POST", "https://proapi.115.com/app/chrome/downurl?t=1&pickcode=secret"
            )
            raise httpx.HTTPStatusError(
                f"Client error '404 Not Found' for url '{request.url}'",
                request=request,
                response=httpx.Response(404, request=request),
            )

    main.services.db_cloud_repo.add({
        "id": "drive-redirect-log", "name": "Log Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_args, **_kwargs: FailingDrive())

    with caplog.at_level("ERROR"), TestClient(main.app) as client:
        response = client.get(
            "/redirect",
            params={
                "path": "/a.mkv", "pickcode": "pc", "driveId": "drive-redirect-log",
                "sig": sign("/a.mkv", "pc", "drive-redirect-log"),
            },
            headers={"User-Agent": "Lavf/60.16.100"}, follow_redirects=False,
        )

    assert response.status_code == 502
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.levelname == "ERROR"
    )
    assert "播放直链解析失败" in logged
    assert "pickcode=secret" not in logged


def test_update_requests_require_management_csrf(monkeypatch):
    from app.contracts.system_updates import UpdateAccepted, SystemUpdateStatus
    from uuid import UUID
    client, csrf = authenticated_client(monkeypatch)
    calls = []
    updater = main.services.system_updates
    monkeypatch.setattr(updater, "status", lambda: SystemUpdateStatus(available=True))

    def submit(operation, services=None, *, automatic=None):
        calls.append((operation, services, automatic))
        return UpdateAccepted(requestId=UUID("10000000-0000-0000-0000-000000000001"))

    monkeypatch.setattr(updater, "submit", submit)
    try:
        for method, suffix, payload in (("POST", "/check", None), ("POST", "/run", {"services": ["pansou"]}),
                                         ("PUT", "/policy", {"automatic": True})):
            path = "/api/v1/system/updates" + suffix
            assert client.request(method, path, json=payload).status_code == 403
            assert client.request(method, path, json=payload, headers={"X-CSRF-Token": "wrong"}).status_code == 403
            assert not calls
        assert client.get("/api/v1/system/updates").status_code == 200
        assert client.post("/api/v1/system/updates/run", json={"services": ["pansou"]}, headers={"X-CSRF-Token": csrf}).status_code == 202
        assert calls == [("update", ["pansou"], None)]
    finally:
        client.__exit__(None, None, None)


def test_update_receipt_resolution_requires_csrf_before_it_can_cancel_an_intent(monkeypatch):
    from app.contracts.system_updates import UpdateRequestReceipt
    from uuid import UUID
    client, csrf = authenticated_client(monkeypatch)
    identifier = UUID('10000000-0000-0000-0000-000000000002')
    calls = []
    def resolve(request_id):
        calls.append(request_id)
        return UpdateRequestReceipt(requestId=request_id, state='not_received')
    monkeypatch.setattr(main.services.system_updates, 'request_status', resolve)
    try:
        path = f'/api/v1/system/updates/requests/{identifier}/resolve'
        assert client.post(path).status_code == 403
        assert client.post(path, headers={'X-CSRF-Token': 'wrong'}).status_code == 403
        assert calls == []
        assert client.post(path, headers={'X-CSRF-Token': csrf}).json()['state'] == 'not_received'
        assert calls == [identifier]
    finally:
        client.__exit__(None, None, None)


def test_settings_probes_return_actionable_errors_without_credentials(monkeypatch):
    from types import SimpleNamespace
    from app.routes import settings

    client, csrf = authenticated_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    try:
        monkeypatch.setattr(settings.PansouSearchEngine, "health", AsyncMock(side_effect=TimeoutError))
        result = client.post("/api/v1/settings/test/pansou", headers=headers, json={"pansouAPIAddress": "http://pansou"})
        assert result.status_code == 504 and "超时" in result.json()["detail"]
        monkeypatch.setattr(settings.httpx.AsyncClient, "post", AsyncMock(return_value=SimpleNamespace(status_code=403)))
        result = client.post("/api/v1/settings/test/telegram", headers=headers,
                             json={"tgChatId": "fixture", "tgBotToken": "fixture-secret", "httpProxy": "   "})
        assert result.status_code == 400
        assert "403" in result.json()["detail"] and "fixture-secret" not in result.text
    finally:
        client.__exit__(None, None, None)


def test_telegram_probe_requires_explicit_token_for_new_proxy(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    CredentialStore.set("telegram.bot.token", "123:saved")
    monkeypatch.setattr(main.services.initialize(), "http_proxy", "http://saved.test")
    sent = AsyncMock(return_value=httpx.Response(200))
    monkeypatch.setattr(httpx.AsyncClient, "post", sent)

    def probe(**fields):
        return client.post("/api/v1/settings/test/telegram", headers={"X-CSRF-Token": csrf},
                           json={"tgChatId": "chat", **fields})

    try:
        assert probe(httpProxy="http://other.test").status_code == 400
        for value in ("/", "?", "#", "@", " ", "\n", "%2f", "\\"):
            result = probe(tgBotToken=f"123:{value}hidden")
            assert result.status_code == 400 and "hidden" not in result.text
        sent.assert_not_awaited()
        assert probe().status_code == 200
        assert probe(httpProxy=" http://saved.test ").status_code == 200
        assert probe(httpProxy="http://other.test", tgBotToken="123:new").status_code == 200
        assert [call.args[0].split("/bot")[1] for call in sent.await_args_list] == [
            "123:saved/sendMessage", "123:saved/sendMessage", "123:new/sendMessage",
        ]
    finally:
        client.__exit__(None, None, None)


def test_transfer_observation_requires_session_csrf_and_bound_payload(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    try:
        url = "/api/v1/jobs/media:unrelated/transfer-observations"
        body = {"scopeKey": "a" * 64, "operationId": str(uuid.uuid4())}
        assert client.post(url, json=body).status_code == 403
        assert client.post(url, headers={"X-CSRF-Token": "other"}, json=body).status_code == 403
        assert client.get(url).status_code == 404
        assert client.post(url, json={}, headers={"X-CSRF-Token": csrf}).status_code == 422
        assert client.post(url, json=body, headers={"X-CSRF-Token": csrf}).status_code == 409
    finally:
        client.__exit__(None, None, None)

def test_file_review_refusal_is_only_proven_for_this_pre_admission_invocation(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    request_id = str(uuid.uuid4())
    url = "/api/v1/tasks/fixture-a/replace-source"
    body = {"taskVersion": "one", "transferVersion": "two", "reuseOnly": True}
    headers = {"X-CSRF-Token": csrf, "X-AutoMedia-Review-Request": request_id}
    try:
        # Invalid combination is rejected locally before reading any source or creating a task.
        result = client.post(url, json=body, headers=headers)
        assert result.status_code == 409
        assert result.json()["reviewRejection"] == {
            "outcome": "not_submitted", "taskId": "fixture-a",
            "operation": "replace-source", "requestId": request_id,
        }
        assert result.headers["cache-control"] == "no-store"
        # Legacy clients still get their original JSON detail, no pretend receipt.
        original = client.post(url, json=body, headers={"X-CSRF-Token": csrf})
        assert original.status_code == 409 and original.json() == {"detail": result.json()["detail"]}
        for response, status in [
            (client.post(url, json={**body, "reuseOnly": False}, headers=headers), 404),
            (client.post(url, json={}, headers=headers), 422),
            (client.post(url, json=body, headers={**headers, "X-AutoMedia-Review-Request": "not-an-id"}), 422),
            (client.post(url, json=body), 403),
        ]:
            assert response.status_code == status and "reviewRejection" not in response.json()
    finally:
        client.__exit__(None, None, None)


def test_file_review_scope_tracks_authenticated_session_not_credentials(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    try:
        first = client.get("/api/v1/auth/session").json()
        scope = first["fileReviewScope"]
        assert re.fullmatch(r"[a-f0-9]{64}", scope) and scope != csrf
        assert client.get("/api/v1/auth/session").json()["fileReviewScope"] == scope
        assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": scope}).status_code == 403
        assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/v1/auth/session").json()["fileReviewScope"] is None
        again = client.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}).json()
        assert again["fileReviewScope"] != scope and again["fileReviewScope"] != again["csrfToken"]
        assert client.get("/api/v1/auth/session").json()["fileReviewScope"] == again["fileReviewScope"]
    finally:
        client.__exit__(None, None, None)

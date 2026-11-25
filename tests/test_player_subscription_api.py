"""Real login, CSRF separation and the observed Rex request lifecycle."""

import hashlib
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.db import Database


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    monkeypatch.setattr(main, "run_redirect_server", AsyncMock())
    main.security.rate_limiter.reset("testclient")
    with TestClient(main.app) as test_client:
        login = test_client.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"})
        csrf = {"X-CSRF-Token": login.json()["csrfToken"]}
        assert test_client.put("/api/v1/player-subscriptions", headers=csrf,
                               json={"enabled": True, "allowRemove": True}).status_code == 200
        yield test_client, csrf
        conn = Database.connect()
        try:
            with conn:
                conn.execute("UPDATE player_subscription_settings SET enabled=0,allow_remove=0")
                conn.execute("UPDATE player_session SET revoked_at=1")
        finally:
            conn.close()
    main.security.rate_limiter.reset("testclient")


def token(client, *, form=False):
    values = {"username": "automedia", "password": "correct-horse-battery-staple"}
    response = client.post("/api/v1/login/access-token", **({"data": values} if form else {"json": values}))
    assert response.status_code == 200
    assert response.json()["expires_in"] == 30 * 86400
    return response.json()["access_token"]


def create(client, headers, tmdb_id, season=None):
    body = {"media_source": "themoviedb", "media_id": str(tmdb_id), "tmdbid": str(tmdb_id),
            "name": "测试作品", "year": "2026", "type": "电影" if season is None else "电视剧"}
    if season is not None:
        body["season"] = str(season)
    return client.post("/api/v1/subscribe/", headers=headers, json=body)


@pytest.mark.parametrize("form", [False, True])
def test_login_has_no_admin_cookie_and_only_stores_token_hash(client, form):
    api, _ = client
    api.cookies.clear()
    value = token(api, form=form)
    assert not api.cookies
    conn = Database.connect()
    try:
        rows = conn.execute("SELECT * FROM player_session WHERE token_sha256=?",
                            (hashlib.sha256(value.encode()).hexdigest(),)).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and value not in str([dict(r) for r in rows])
    assert api.get("/api/v1/subscribe/user/automedia", headers={"Authorization": "Bearer " + value}).status_code == 200


def test_observed_create_list_lookup_cancel_and_reconnect(client):
    api, _ = client
    headers = {"Authorization": "Bearer " + token(api)}
    tmdb_id = int(uuid4().int % 1000000000) + 1000000000
    first = create(api, headers, tmdb_id)
    assert first.status_code == 200
    identifier = first.json()["data"]["id"]
    assert type(identifier) is int
    assert create(api, headers, tmdb_id).json()["data"]["id"] == identifier
    path = f"/api/v1/subscribe/media/tmdb:{tmdb_id}"
    item = api.get(path, headers=headers).json()
    assert item["id"] == identifier and item["type"] == "电影" and item["year"] == "2026"
    second_headers = {"Authorization": "Bearer " + token(api)}
    assert any(i["id"] == identifier for i in api.get("/api/v1/subscribe/user/automedia", headers=second_headers).json())
    assert api.get("/api/v1/subscribe/user/someone-else", headers=headers).json() == []
    assert api.delete(path, headers=second_headers).json() == {"success": True, "message": None, "data": {}}
    assert api.get(path, headers=headers).json()["id"] is None
    assert create(api, headers, tmdb_id).json()["data"]["id"] == identifier
    api.delete(path, headers=headers)


@pytest.mark.parametrize("kind,season", [("movie", None), ("tv", 0)])
def test_rex_lists_and_cancels_native_subscriptions_without_a_player_create(client, kind, season):
    api, csrf = client
    tmdb_id = int(uuid4().int % 1000000000) + 1000000000
    response = api.post("/api/v1/subscriptions", headers=csrf, json={
        "title": "管理端已订阅", "tmdbId": tmdb_id, "kind": kind, "season": season,
        "releaseDate": "2024-01-02", "firstAirDate": "2025-02-03", "posterPath": "/native.jpg",
        "resolution": "4K", "quality": "HDR", "startEpisode": 3,
    })
    assert response.status_code == 200
    native_id = response.json()["id"]
    job_id = response.json()["jobId"]
    headers = {"Authorization": "Bearer " + token(api)}
    path = f"/api/v1/subscribe/media/tmdb:{tmdb_id}" + ("?season=0" if season == 0 else "")
    item = api.get(path, headers=headers).json()
    assert type(item["id"]) is int and item["name"] == "管理端已订阅"
    assert item["season"] == season and item["year"] == ("2024" if kind == "movie" else "2025")
    assert item["poster"] == "https://image.tmdb.org/t/p/w342/native.jpg"
    assert item in api.get("/api/v1/subscribe/user/automedia", headers=headers).json()
    # Connecting and listing must not attach a player source or enqueue work.
    conn = Database.connect()
    try:
        assert conn.execute("SELECT source FROM subscription_source WHERE subscription_id=?", (native_id,)).fetchone()[0] == "native"
        assert conn.execute("SELECT COUNT(*) FROM job_run WHERE target_id=?", (native_id,)).fetchone()[0] == 1
    finally:
        conn.close()
    assert api.delete(path, headers=headers).status_code == 200
    assert api.get(path, headers=headers).json()["id"] is None
    conn = Database.connect()
    try:
        saved = conn.execute("SELECT * FROM subscription WHERE id=?", (native_id,)).fetchone()
        assert not saved["enabled"] and saved["archived_at"] and saved["player_cancelled_at"]
        assert conn.execute("SELECT state FROM job_run WHERE id=?", (job_id,)).fetchone()[0] == "cancelled"
    finally:
        conn.close()
    assert create(api, headers, tmdb_id, season).json()["data"]["id"] == item["id"]
    assert api.get(path, headers=headers).json()["name"] == "管理端已订阅"
    # A subsequent management pause must still prevent player reactivation.
    assert api.put(f"/api/v1/subscriptions/{native_id}", headers=csrf, json={"enabled": False}).status_code == 200
    assert api.get(path, headers=headers).json()["id"] is None
    assert create(api, headers, tmdb_id, season).status_code == 409
    api.delete(f"/api/v1/subscriptions/{native_id}", headers=csrf)


def test_explicit_specials_are_not_removed_with_the_first_season(client):
    api, _ = client
    headers = {"Authorization": "Bearer " + token(api)}
    tmdb_id = int(uuid4().int % 1000000000) + 1000000000
    assert create(api, headers, tmdb_id, 0).status_code == 200
    assert create(api, headers, tmdb_id, 1).status_code == 200
    path = f"/api/v1/subscribe/media/tmdb:{tmdb_id}"
    assert api.delete(path, headers=headers).status_code == 409
    assert api.delete(path + "?season=0&season=1", headers=headers).status_code == 422
    assert api.delete(path + "?season=1", headers=headers).status_code == 200
    assert api.get(path + "?season=0", headers=headers).json()["season"] == 0
    api.delete(path + "?season=0", headers=headers)


def test_player_token_cannot_access_management_and_admin_cookie_is_not_player_login(client):
    api, _ = client
    assert api.get("/api/v1/subscribe/user/automedia").status_code == 401
    value = token(api)
    api.cookies.clear()
    headers = {"Authorization": "Bearer " + value}
    for path in ["/api/v1/settings", "/api/v1/player-subscriptions", "/api/v1/subscriptions", "/api/v1/cloud-drives"]:
        assert api.get(path, headers=headers).status_code == 401
    assert api.delete("/api/v1/player-subscriptions/sessions", headers=headers).status_code == 401
    assert api.post("/api/v1/subscribe/unknown", headers=headers).status_code == 401


def test_revoke_disable_and_password_rotation_invalidate_player_sessions(client, monkeypatch):
    api, csrf = client
    path = "/api/v1/subscribe/user/automedia"
    headers = {"Authorization": "Bearer " + token(api)}
    assert api.delete("/api/v1/player-subscriptions/sessions").status_code == 403
    assert api.delete("/api/v1/player-subscriptions/sessions", headers=csrf).status_code == 200
    assert api.get(path, headers=headers).status_code == 401
    headers = {"Authorization": "Bearer " + token(api)}
    monkeypatch.setenv("MEDIAAUTO_ADMIN_PASSWORD", "another-management-password")
    assert api.get(path, headers=headers).status_code == 401
    monkeypatch.setenv("MEDIAAUTO_ADMIN_PASSWORD", "correct-horse-battery-staple")
    assert api.get(path, headers=headers).status_code == 401
    assert api.put("/api/v1/player-subscriptions", headers=csrf, json={"enabled": False}).status_code == 200
    assert api.get(path, headers=headers).status_code == 401
    assert api.post("/api/v1/login/access-token", json={}).status_code == 401


def test_remove_permission_and_management_settings_need_separate_authorization(client):
    api, csrf = client
    headers = {"Authorization": "Bearer " + token(api)}
    assert api.put("/api/v1/player-subscriptions", json={"enabled": True}).status_code == 403
    api.put("/api/v1/player-subscriptions", headers=csrf, json={"enabled": True, "allowRemove": False})
    response = api.delete("/api/v1/subscribe/media/tmdb:969681", headers=headers)
    assert response.status_code == 403
    assert response.json() == {"success": False, "message": "播放器取消订阅未启用", "data": {}}


def test_disallowed_rex_cancel_leaves_native_subscription_visible_and_active(client):
    api, csrf = client
    tmdb_id = int(uuid4().int % 1000000000) + 1000000000
    response = api.post("/api/v1/subscriptions", headers=csrf,
                        json={"title": "只读可见", "tmdbId": tmdb_id, "kind": "movie"})
    assert response.status_code == 200
    headers = {"Authorization": "Bearer " + token(api)}
    path = f"/api/v1/subscribe/media/tmdb:{tmdb_id}"
    api.put("/api/v1/player-subscriptions", headers=csrf, json={"enabled": True, "allowRemove": False})
    assert api.delete(path, headers=headers).status_code == 403
    assert api.get(path, headers=headers).json()["name"] == "只读可见"
    api.delete(f"/api/v1/subscriptions/{response.json()['id']}", headers=csrf)


def test_management_and_player_login_share_failure_limit(client):
    api, _ = client
    for _ in range(5):
        assert api.post("/api/v1/login/access-token", json={"username": "automedia", "password": "bad"}).status_code == 401
    assert api.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}).status_code == 429


def test_expiry_and_compatible_recovery_hold_reject_player_requests(client, monkeypatch):
    api, _ = client
    value = token(api)
    headers = {"Authorization": "Bearer " + value}
    conn = Database.connect()
    try:
        with conn:
            conn.execute("UPDATE player_session SET expires_at=1 WHERE token_sha256=?", (hashlib.sha256(value.encode()).hexdigest(),))
    finally:
        conn.close()
    assert api.get("/api/v1/subscribe/user/automedia", headers=headers).status_code == 401
    monkeypatch.setenv("MEDIAAUTO_PLAYER_SUBSCRIPTIONS_HOLD", "true")
    assert api.post("/api/v1/login/access-token", json={}).status_code == 503


def test_renaming_shared_account_rotates_both_logins_and_preserves_subscription(client, monkeypatch):
    api, _ = client
    old_headers = {"Authorization": "Bearer " + token(api)}
    movie = uuid4().int % 1000000000 + 1000000000
    identifier = create(api, old_headers, movie).json()["data"]["id"]
    with Database.connect() as conn:
        conn.execute("UPDATE subscription_source SET source='player:luochen' WHERE subscription_id = "
                     "(SELECT subscription_id FROM player_subscription_id WHERE id=?)", (identifier,))
    conn.close()
    monkeypatch.setenv("MEDIAAUTO_ADMIN_USERNAME", "家庭影院")
    assert api.get("/api/v1/auth/session").json()["authenticated"] is False
    assert api.get("/api/v1/subscribe/user/家庭影院", headers=old_headers).status_code == 401
    credentials = {"username": "家庭影院", "password": "correct-horse-battery-staple"}
    for path in ("/api/v1/auth/login", "/api/v1/login/access-token"):
        assert api.post(path, json={**credentials, "username": "automedia"}).status_code == 401
    assert api.post("/api/v1/auth/login", json={"password": credentials["password"]}).status_code == 422
    assert api.post("/api/v1/auth/login", json=credentials).status_code == 200
    assert api.get("/api/v1/player-subscriptions").json()["username"] == credentials["username"]
    response = api.post("/api/v1/login/access-token", data=credentials)
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    assert any(row["id"] == identifier for row in api.get("/api/v1/subscribe/user/家庭影院", headers=headers).json())
    assert api.delete(f"/api/v1/subscribe/media/tmdb:{movie}", headers=headers).status_code == 200
    assert create(api, headers, movie).json()["data"]["id"] == identifier

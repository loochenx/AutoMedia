"""Ownership, expiry and rollback contracts. Synthetic admin credentials only."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import AppPaths
from app.console_account import account_connection, current_account
from app.db import Database
from app.security import LoginRateLimiter, SecurityManager, SESSION_COOKIE, REMEMBER_TTL_SECONDS, SESSION_TTL_SECONDS

BOOT = "old-fixture-passphrase"
NEW = "new-fixture-passphrase"


@pytest.fixture
def console(tmp_path, monkeypatch):
    import app.main as main
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "test.sqlite")
    monkeypatch.setattr(AppPaths, "SESSION_KEY", tmp_path / "key")
    monkeypatch.setattr(main.security, "_session_key", None)
    monkeypatch.setattr(main.security, "rate_limiter", LoginRateLimiter())
    monkeypatch.setenv("AUTOMEDIA_ADMIN_PASSWORD", BOOT)
    monkeypatch.setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
    Database.initialize()
    # No production lifespan, workers, 115 or playback.
    return TestClient(main.app, base_url="https://example.test"), main.security


def login(client, user="fixture", password=BOOT, remember=False):
    return client.post("/api/v1/auth/login", json={"username": user, "password": password, "remember": remember})


def change(client, csrf, old=BOOT, new=None, username="fixture"):
    return client.post("/api/v1/auth/account", headers={"X-CSRF-Token": csrf},
                       json={"username": username, "currentPassword": old, "newPassword": new})


@pytest.mark.parametrize("remember,ttl", [(False, SESSION_TTL_SECONDS), (True, REMEMBER_TTL_SECONDS)])
def test_session_restart_expiry_logout(console, monkeypatch, remember, ttl):
    client, manager = console
    monkeypatch.setattr("app.security.time.time", lambda: 2_000_000_000)
    r = login(client, remember=remember)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert all(key in cookie for key in ["httponly", "samesite=strict", "secure"])
    assert (f"max-age={ttl}" in cookie) if remember else ("max-age" not in cookie and "expires" not in cookie)
    assert r.headers["cache-control"] == "no-store"
    token = client.cookies[SESSION_COOKIE]
    independent = SecurityManager()
    assert independent.verify_session(token)["exp"] == 2_000_000_000 + ttl
    other = TestClient(client.app, base_url="https://example.test")
    other_login = login(other, remember=True)
    assert other_login.status_code == 200
    assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": r.json()["csrfToken"]}).status_code == 200
    assert independent.verify_session(token) is None
    assert other.get("/api/v1/auth/session").json()["authenticated"]
    monkeypatch.setattr("app.security.time.time", lambda: 2_000_000_000 + REMEMBER_TTL_SECONDS)
    assert independent.verify_session(other.cookies[SESSION_COOKIE]) is None
    assert not other.get("/api/v1/auth/session").json()["authenticated"]


def test_direct_http_cookie_and_untrusted_forwarded_header(console):
    https, _ = console
    client = TestClient(https.app, base_url="http://testserver")
    client.headers["X-Forwarded-Proto"] = "https"
    r = login(client)
    assert r.status_code == 200 and "secure" not in r.headers["set-cookie"].lower()
    assert client.get("/api/v1/auth/account").json() == {"username": "fixture"}


@pytest.mark.parametrize("username,password", [("fixture", NEW), ("新名字", None), ("新名字", NEW)])
def test_update_revokes_all_sessions_and_player_tokens(console, monkeypatch, username, password):
    client, manager = console
    from app.application.player_access import PlayerAccess
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(AppPaths.DB)) as db:
        db.row_factory = sqlite3.Row
        player = PlayerAccess(db, manager)
        player.configure(True, False)
        req = SimpleNamespace(client=SimpleNamespace(host="player"))
        issued = player.login(req, "fixture", BOOT)
        req.headers = {"Authorization": "Bearer " + issued["access_token"]}
        player.authenticate(req)
        r = login(client)
        csrf = r.json()["csrfToken"]
        token = client.cookies[SESSION_COOKIE]
        other = TestClient(client.app, base_url="https://example.test")
        login(other, remember=True)
        assert change(client, csrf, username=username, new=password).status_code == 200
        assert manager.verify_session(token) is None
        assert not other.get("/api/v1/auth/session").json()["authenticated"]
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as error:
            player.authenticate(req)
        assert error.value.status_code == 401
        assert login(client, "fixture", BOOT).status_code == 401
        assert login(client, username, password or BOOT).status_code == 200
        with account_connection() as conn:
            verifier = conn.execute("SELECT password_verifier FROM console_account").fetchone()[0]
            assert verifier.startswith("pbkdf2-sha256$600000$") and NEW not in verifier and BOOT not in verifier
        # Restarting with stale bootstrap values must never restore the previous account.
        monkeypatch.setenv("AUTOMEDIA_ADMIN_PASSWORD", "unrelated-bootstrap-phrase")
        clean = SecurityManager()
        clean.validate_configuration()
        assert clean.verify_credentials(username, password or BOOT)
        assert not clean.verify_credentials("fixture", "unrelated-bootstrap-phrase")


def test_denied_writes_keep_session_and_hide_validation_input(console):
    client, _ = console
    csrf = login(client).json()["csrfToken"]
    for name, new in [("wrong/name", NEW), ("fixture", None), ("fixture", "tiny")]:
        assert change(client, csrf, username=name, new=new).status_code == 422
    assert change(client, "wrong", new=NEW).status_code == 403
    body = client.post("/api/v1/auth/account", headers={"X-CSRF-Token": csrf},
                       json={"currentPassword": BOOT, "newPassword": NEW})
    assert body.status_code == 422 and BOOT not in body.text and NEW not in body.text
    for _ in range(5):
        assert change(client, csrf, old="wrong", new=NEW).status_code == 403
    assert change(client, csrf, new=NEW).status_code == 429
    assert client.get("/api/v1/auth/account").json() == {"username": "fixture"}
    assert not current_account().revision


def test_unexpired_previous_version_cookie_and_rollback_boundary(console):
    import base64
    import hashlib
    import hmac
    import json
    import time
    client, manager = console
    def b64(v):
        return base64.urlsafe_b64encode(v).rstrip(b"=").decode()
    payload = b64(json.dumps({"exp": int(time.time()) + 60, "csrf": "legacy"}).encode())
    key = hmac.digest(AppPaths.SESSION_KEY.read_bytes() if AppPaths.SESSION_KEY.exists() else manager._ensure_session_key(),
                      b"automedia-admin-session\0" + json.dumps(["fixture", BOOT]).encode(), "sha256")
    old = payload + "." + b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
    assert manager.verify_session(old)["csrf"] == "legacy"
    r = login(client, remember=True)
    assert manager.verify_session(client.cookies[SESSION_COOKIE][3:]) is None
    assert change(client, r.json()["csrfToken"], username="revised").status_code == 200
    assert manager.verify_session(old) is None


def test_missing_store_fails_closed(console, monkeypatch, tmp_path):
    import sqlite3
    _, manager = console
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "absent.sqlite")
    with pytest.raises(sqlite3.Error):
        manager.verify_credentials("fixture", BOOT)
    assert not AppPaths.DB.exists()


def test_two_editors_cannot_overwrite_with_stale_confirmation(console, monkeypatch):
    """Two normal tabs confirm different changes against one account revision."""
    import concurrent.futures
    import threading
    from fastapi import HTTPException
    import app.security as auth
    client, manager = console
    login(client)
    token = client.cookies[SESSION_COOKIE]
    barrier = threading.Barrier(2, timeout=8)
    original = auth.make_verifier
    old_verified_account = manager.verified_account("fixture", BOOT)
    assert old_verified_account
    def simultaneous_hash(password):
        digest = original(password)
        barrier.wait()
        return digest
    monkeypatch.setattr(auth, "make_verifier", simultaneous_hash)
    def save(name):
        try:
            manager.change_account(token, BOOT, name, None)
            return 200
        except HTTPException as exc:
            return exc.status_code
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, ["first-editor", "second-editor"]))
    assert sorted(results) == [200, 409]
    assert manager.verify_session(token) is None
    # A login that had already passed its password check cannot issue a new-generation cookie.
    stale, _ = manager.create_session(True, old_verified_account)
    assert not manager.verify_session(stale)


def test_login_from_browser_requires_json_and_same_site(console):
    client, _ = console
    payload = {"username": "fixture", "password": BOOT}
    assert client.post("/api/v1/auth/login", headers={"Sec-Fetch-Site": "cross-site"}, json=payload).status_code == 403
    import json
    assert client.post("/api/v1/auth/login", content=json.dumps(payload)).status_code in {403, 422}
    assert SESSION_COOKIE not in client.cookies


def test_delayed_player_sync_preserves_newly_signed_in_device(console, monkeypatch):
    """One old request pauses before reconciling while the user updates and signs in."""
    from contextlib import closing
    import concurrent.futures
    import sqlite3
    import threading
    from app.application.player_access import PlayerAccess
    client, manager = console
    csrf = login(client).json()["csrfToken"]
    paused, resume = threading.Event(), threading.Event()
    with closing(sqlite3.connect(AppPaths.DB)) as db:
        db.row_factory = sqlite3.Row
        player = PlayerAccess(db, manager)
        player.configure(True, False)
        # First request is on a different request connection, like two devices.
        def old_request():
            with closing(sqlite3.connect(AppPaths.DB)) as old_conn:
                old_conn.row_factory = sqlite3.Row
                old = SecurityManager()
                original = old.player_credential_tag
                def slow_first_read(account=None):
                    tag = original(account)
                    if not paused.is_set():
                        paused.set()
                        assert resume.wait(10)
                    return tag
                monkeypatch.setattr(old, "player_credential_tag", slow_first_read)
                return PlayerAccess(old_conn, old).sync_credentials()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(old_request)
            try:
                assert paused.wait(8)
                assert change(client, csrf, username="revised").status_code == 200
                req = SimpleNamespace(client=SimpleNamespace(host="fixture-player"))
                issued = player.login(req, "revised", BOOT)
                req.headers = {"Authorization": "Bearer " + issued["access_token"]}
            finally:
                resume.set()
            assert future.result(timeout=8) == manager.player_credential_tag()
        # The committed new-generation token survived the late old request.
        player.authenticate(req)


@pytest.mark.parametrize("role", ["candidate-data", "recovery-data",
    "cold-performance-20261225-185800-ca11ab1e0000/old-1/data",
    "cold-performance-20261225-185800-ca11ab1e0000/candidate-2/data"])
def test_normal_hold_probe_uses_private_credentials_on_managed_copy(console, tmp_path, monkeypatch, role):
    from contextlib import closing, nullcontext
    import secrets
    import sqlite3
    from tools.nas_offline_boot import install_copy_fixture
    client, manager = console
    csrf = login(client).json()["csrfToken"]
    assert change(client, csrf, username="private-fixture", new=NEW).status_code == 200
    assert login(client, "private-fixture", NEW).status_code == 200
    owner_session = client.cookies[SESSION_COOKIE]
    source = AppPaths.DB
    batch = tmp_path / "trial"
    frozen = batch / "data" / "automedia.sqlite"
    target = batch / role / "automedia.sqlite"
    for path in (frozen, target):
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(source)) as before, closing(sqlite3.connect(path)) as copy:
            before.backup(copy)
    def contents(path):
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as conn:
            return conn.execute("SELECT * FROM console_account").fetchall()
    before = contents(source)
    name, password = "probe-" + secrets.token_hex(8), secrets.token_urlsafe(32)
    with pytest.raises(RuntimeError):
        install_copy_fixture(source.parent, batch, role, name, password)
    with pytest.raises(RuntimeError):
        install_copy_fixture(frozen.parent, batch, role, name, password)
    install_copy_fixture(target.parent, batch, role, name, password)
    with monkeypatch.context() as isolated:
        isolated.setattr(AppPaths, "DB", target)
        isolated.setenv("AUTOMEDIA_ADMIN_USERNAME", name)
        isolated.setenv("AUTOMEDIA_ADMIN_PASSWORD", password)
        isolated.setenv("AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD", "true" if role == "recovery-data" else "false")
        probe = TestClient(client.app, base_url="https://example.test")
        assert login(probe, name, password).status_code == 200
        assert probe.get("/api/v1/auth/account").json() == {"username": name}
        if role == "recovery-data":
            # Only the temporary DB belongs to this fixture; never initialize
            # the main process-wide workers and their default data paths.
            import app.main as main
            with closing(sqlite3.connect(target, check_same_thread=False)) as hold_db:
                isolated.setattr(main.services, "_instance", SimpleNamespace(
                    db_conn=SimpleNamespace(connection=lambda: hold_db, request_scope=nullcontext)))
                assert probe.post("/api/v1/login/access-token", json={}).status_code == 503
        assert not manager.verify_session(owner_session)
        assert not manager.verify_credentials("private-fixture", NEW)
    assert manager.verify_session(owner_session)
    assert contents(frozen) == contents(source) == before
    assert contents(target) != before


def test_private_probe_supports_legacy_baseline_without_mutating_frozen_backup(tmp_path, monkeypatch):
    from contextlib import closing
    import os
    import secrets
    import sqlite3
    from tools import nas_offline_boot as probe
    source = tmp_path / "data" / "automedia.sqlite"
    source.parent.mkdir()
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("CREATE TABLE schema_migration(version TEXT)")
        db.execute("INSERT INTO schema_migration VALUES('v140_offline_baseline')")
    frozen = source.read_bytes()
    name, password = "probe-" + secrets.token_hex(8), secrets.token_urlsafe(32)
    for role in ("old-1", "candidate-1"):
        path = tmp_path / "cold-performance-20261225-185800-ca11ab1e0000" / role / "data"
        path.mkdir(parents=True)
        private = path / "automedia.sqlite"
        private.write_bytes(frozen)
        relative = path.relative_to(tmp_path).as_posix()
        probe.install_copy_fixture(path, tmp_path, relative, name, password)
        assert private.read_bytes() == frozen
        if role == "old-1":
            # Genuine pre-feature binary ignores v141 metadata and uses its
            # disposable bootstrap account. There is no managed verifier to read.
            with closing(sqlite3.connect(private)) as conn, conn:
                conn.execute("INSERT INTO schema_migration VALUES('v141_console_account')")
            before = private.read_bytes()
            with monkeypatch.context() as m:
                m.setattr(probe, "find_spec", lambda _: None)
                probe.install_copy_fixture(path, tmp_path, relative, name, password)
            assert private.read_bytes() == before
        for bad in ("data", relative + "/../data", "../live/data"):
            with pytest.raises(RuntimeError):
                probe.install_copy_fixture(path, tmp_path, bad, name, password)
        private.unlink()
        os.link(source, private)
        with pytest.raises(RuntimeError):
            probe.install_copy_fixture(path, tmp_path, relative, name, password)
        private.unlink()
        private.symlink_to(source)
        with pytest.raises(RuntimeError):
            probe.install_copy_fixture(path, tmp_path, relative, name, password)
    assert source.read_bytes() == frozen

@pytest.mark.parametrize("damage", ["remove", "partial", "invalid-verifier", "invalid-revision"])
def test_corrupt_managed_account_never_revives_bootstrap_login(console, damage):
    client, manager = console
    assert change(client, login(client).json()["csrfToken"], username="revised", new=NEW).status_code == 200
    with account_connection(write=True) as conn:
        conn.execute({"remove":"DELETE FROM console_account", "partial":"UPDATE console_account SET revision=''",
                      "invalid-verifier":"UPDATE console_account SET password_verifier='pbkdf2-sha256$600000$bad'",
                      "invalid-revision":"UPDATE console_account SET revision='partial'"}[damage])
    with pytest.raises(RuntimeError):
        manager.validate_configuration()
    with pytest.raises(RuntimeError):
        manager.verify_credentials("fixture", BOOT)

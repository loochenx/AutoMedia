"""Black-box checks for the isolated Forward contract capture mock."""

import importlib.util
import json
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


SPEC = importlib.util.spec_from_file_location(
    "forward_subscription_capture",
    Path(__file__).parents[1] / "tools" / "forward_subscription_capture.py",
)
assert SPEC and SPEC.loader
capture = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = capture
SPEC.loader.exec_module(capture)


@pytest.fixture()
def mock_server(tmp_path):
    record_file = tmp_path / "capture.jsonl"
    state = capture.CaptureState(record_file=record_file, username="temporary-user", password="temporary-password")
    # socketpair exercises the HTTP parser/handler without binding a host port.
    yield SimpleNamespace(state=state), record_file


def request(server, method, path, body=None, token=None, content_type="application/json"):
    headers = {"Content-Type": content_type}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_body = (body or "").encode("utf-8")
    headers["Content-Length"] = str(len(raw_body))
    request_head = "\r\n".join([f"{method} {path} HTTP/1.1", "Host: capture.test", *[f"{name}: {value}" for name, value in headers.items()], "", ""]).encode("ascii")
    client, handler_socket = socket.socketpair()
    client.settimeout(1)
    def serve_one():
        try:
            capture.CaptureHandler(handler_socket, ("local", 0), server)
        finally:
            handler_socket.close()

    thread = threading.Thread(target=serve_one, daemon=True)
    thread.start()
    client.sendall(request_head + raw_body)
    chunks = []
    while True:
        try:
            data = client.recv(4096)
        except TimeoutError:
            break
        if not data:
            break
        chunks.append(data)
    client.close()
    thread.join()
    head, response_body = b"".join(chunks).split(b"\r\n\r\n", 1)
    return int(head.split()[1]), json.loads(response_body)


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_mock_login_connection_and_subscription_lifecycle_are_recorded_without_secrets(mock_server):
    server, record_file = mock_server
    status, login = request(
        server, "POST", "/api/v1/login/access-token",
        "username=temporary-user&password=temporary-password",
        content_type="application/x-www-form-urlencoded",
    )
    assert status == 200
    token = login["access_token"]
    assert request(server, "GET", "/api/v1/system/ping", token=token)[0] == 200
    status, created = request(
        server, "POST", "/api/v1/subscribe/",
        json.dumps({"media_source": "themoviedb", "media_id": 603, "season": 2, "password": "never-record"}),
        token,
    )
    assert status == 200
    assert created == {"success": True, "message": None, "data": {"id": 1}}
    listed = request(server, "GET", "/api/v1/subscribe/", token=token)[1]
    assert len(listed) == 1 and listed[0]["id"] == 1 and listed[0]["tmdbid"] == 603 and listed[0]["season"] == 2
    assert request(server, "DELETE", "/api/v1/subscribe/1", token=token) == (200, {"success": True, "message": None, "data": {}})

    saved = record_file.read_text(encoding="utf-8")
    assert "temporary-password" not in saved
    assert "never-record" not in saved
    create_record = next(item for item in records(record_file) if item["outcome"] == "mock_subscription_create")
    assert create_record["body"]["password"] == "<redacted>"
    assert create_record["identity"] == {"media_id": 603, "tmdb_id": 603, "season": 2}


def test_media_lookup_redacts_sensitive_query_and_unknown_route_is_rejected(mock_server):
    server, record_file = mock_server
    _, login = request(server, "POST", "/api/v1/login/access-token", "username=temporary-user&password=temporary-password", content_type="application/x-www-form-urlencoded")
    token = login["access_token"]
    status, _ = request(server, "GET", "/api/v1/subscribe/media/603?media_source=themoviedb&season=1&token=not-kept", token=token)
    assert status == 200
    status, rejected = request(server, "POST", "/api/v1/guessed-route", json.dumps({"token": "nope"}), token)
    assert status == 404
    assert rejected["message"] == "unknown route; recorded and rejected"

    lookup, unknown = records(record_file)[-2:]
    assert lookup["identity"] == {"media_id": "603", "tmdb_id": "603", "season": "1"}
    assert lookup["query"]["token"] == ["<redacted>"]
    assert unknown["known_route"] is False
    assert unknown["outcome"] == "rejected_unknown_route"


def test_non_loopback_bind_requires_explicit_flag(monkeypatch):
    monkeypatch.setattr("sys.argv", ["capture", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit):
        capture.main()


def test_observed_json_login_and_user_list_are_authenticated_and_redact_path_username(mock_server):
    server, record_file = mock_server
    path = "/api/v1/subscribe/user/temporary-user"
    assert request(server, "GET", path)[0] == 401
    _, login = request(server, "POST", "/api/v1/login/access-token", json.dumps({
        "username": "temporary-user", "password": "temporary-password",
    }))
    assert request(server, "GET", path, token=login["access_token"]) == (200, [])
    row = records(record_file)[-1]
    assert row["known_route"] is True and row["outcome"] == "mock_user_subscription_list"
    assert row["path"] == "/api/v1/subscribe/user/{username}"
    assert "temporary-user" not in record_file.read_text()
    assert "temporary-password" not in record_file.read_text()
    assert login["access_token"] not in record_file.read_text()


def test_user_list_returns_only_mock_account_items_and_preserves_other_unknown_routes(mock_server):
    server, _record_file = mock_server
    token = server.state.session
    _, created = request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": "themoviedb", "media_id": 969681,
    }), token)
    listed = request(server, "GET", "/api/v1/subscribe/user/temporary-user", token=token)[1]
    assert len(listed) == 1 and listed[0]["id"] == created["data"]["id"]
    assert request(server, "GET", "/api/v1/subscribe/user/someone-else", token=token) == (200, [])
    assert request(server, "GET", "/api/v1/subscribe/user/temporary-user/unknown", token=token)[0] == 404


def test_observed_prefixed_lookup_returns_an_object_with_exact_namespace_and_season(mock_server):
    server, record_file = mock_server
    token = server.state.session
    path = "/api/v1/subscribe/media/tmdb:969681"
    assert request(server, "GET", path, token=token)[1]["id"] is None
    assert records(record_file)[-1]["identity"] == {"media_id": "tmdb:969681", "tmdb_id": 969681}
    request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": "douban", "media_id": 969681, "season": 1,
    }), token)
    assert request(server, "GET", path, token=token)[1]["id"] is None
    _, created = request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": "themoviedb", "media_id": 969681, "season": 2,
    }), token)
    matched = request(server, "GET", path + "?season=2", token=token)[1]
    assert matched["id"] == created["data"]["id"] and matched["season"] == 2
    assert request(server, "GET", path + "?season=1", token=token)[1]["id"] is None
    assert request(server, "GET", "/api/v1/subscribe/media/969681?media_source=themoviedb&season=2", token=token) == (200, matched)


@pytest.mark.parametrize("key", ["tmdb:0", "tmdb:-1", "tmdb:%EF%BC%91%EF%BC%92", "tmdb:12oops"])
def test_malformed_prefixed_id_is_not_promoted_to_tmdb_identity(mock_server, key):
    server, record_file = mock_server
    assert request(server, "GET", "/api/v1/subscribe/media/" + key, token=server.state.session)[0] == 422
    assert "tmdb_id" not in records(record_file)[-1]["identity"]


def create(server, media_id="969681", *, season=None, source="themoviedb", kind="电影"):
    body = {"media_source": source, "media_id": media_id, "tmdbid": media_id,
            "name": "测试作品", "type": kind, "year": "2026"}
    if season is not None:
        body["season"] = season
    status, result = request(server, "POST", "/api/v1/subscribe/", json.dumps(body), server.state.session)
    assert status == 200 and result["success"] is True
    return result["data"]["id"]


def test_rex_movie_and_string_season_return_numeric_ids_and_record_semantics(mock_server):
    server, record_file = mock_server
    movie = create(server)
    season = create(server, "213375", season="1", kind="电视剧")
    listed = request(server, "GET", "/api/v1/subscribe/", token=server.state.session)[1]
    assert [item["id"] for item in listed] == [movie, season] == [1, 2]
    assert listed[0]["tmdbid"] == 969681 and listed[0]["season"] is None
    assert listed[1]["tmdbid"] == 213375 and listed[1]["season"] == 1
    assert all(type(item["id"]) is int for item in listed)
    created = [row for row in records(record_file) if row["outcome"] == "mock_subscription_create"]
    assert created[1]["body"]["season"] == "1"
    assert created[1]["body"]["type"] == "电视剧"
    assert created[1]["body"]["media_source"] == "themoviedb"
    assert created[1]["response"]["success"] is True
    assert created[1]["response"]["data"]["id"] == 2
    assert created[1]["http_status"] == 200
    assert created[1]["body"]["name"] == "<str>"


def test_read_numeric_id_then_cancel_preserves_other_subscription_and_is_idempotent(mock_server):
    server, record_file = mock_server
    movie = create(server)
    tv = create(server, "213375", season="1", kind="电视剧")
    path = "/api/v1/subscribe/media/tmdb:969681"
    item = request(server, "GET", path, token=server.state.session)[1]
    assert type(item["id"]) is int and item["id"] == movie
    assert request(server, "GET", f"/api/v1/subscribe/{movie}", token=server.state.session)[1] == item
    for _ in range(2):
        assert request(server, "DELETE", f"/api/v1/subscribe/{item['id']}", token=server.state.session)[1]["success"] is True
    assert request(server, "GET", path, token=server.state.session)[1]["id"] is None
    listed = request(server, "GET", "/api/v1/subscribe/", token=server.state.session)[1]
    assert [item["id"] for item in listed] == [tv]
    assert records(record_file)[-3]["outcome"] == "mock_subscription_delete"


def test_media_cancel_requires_exact_tv_season_and_keeps_s00_and_other_sources(mock_server):
    server, _record_file = mock_server
    special = create(server, "213375", season="0", kind="电视剧")
    first = create(server, "213375", season="1", kind="电视剧")
    second = create(server, "213375", season="2", kind="电视剧")
    other_source = create(server, "213375", season="1", source="douban", kind="电视剧")
    path = "/api/v1/subscribe/media/tmdb:213375"
    assert request(server, "DELETE", path, token=server.state.session)[0] == 422
    assert len(server.state.subscriptions) == 4
    assert request(server, "DELETE", path + "?season=1", token=server.state.session)[1]["success"] is True
    assert set(server.state.subscriptions) == {special, second, other_source}
    assert first not in server.state.subscriptions
    assert request(server, "DELETE", path + "?season=-1", token=server.state.session)[0] == 422
    assert request(server, "DELETE", path + "?season=0&season=2", token=server.state.session)[0] == 422


def test_movie_can_cancel_by_prefixed_identity(mock_server):
    server, _record_file = mock_server
    create(server)
    assert request(server, "DELETE", "/api/v1/subscribe/media/tmdb:969681", token=server.state.session)[1]["success"] is True
    assert server.state.subscriptions == {}


def test_private_checkpoint_preserves_session_and_never_resurrects_deleted_test(tmp_path):
    record, checkpoint = tmp_path / "phone.jsonl", tmp_path / "phone.state.json"
    first = capture.CaptureState(record, "temporary-user", "temporary-password", state_file=checkpoint)
    first_server = SimpleNamespace(state=first)
    identifier = create(first_server)
    restored = capture.CaptureState(record, "temporary-user", "temporary-password", state_file=checkpoint)
    assert restored.session == first.session and restored.next_subscription == 2
    server = SimpleNamespace(state=restored)
    assert request(server, "DELETE", f"/api/v1/subscribe/{identifier}", token=first.session)[1]["success"]
    final = capture.CaptureState(record, "temporary-user", "temporary-password", state_file=checkpoint)
    assert final.session == first.session and final.subscriptions == {} and final.next_subscription == 2
    assert create(SimpleNamespace(state=final), "213375", season="1", kind="电视剧") == 2
    assert checkpoint.stat().st_mode & 0o777 == 0o600
    assert "temporary-password" not in checkpoint.read_text() and "temporary-user" not in checkpoint.read_text()
    assert first.session not in record.read_text()
    assert "access_token" not in checkpoint.read_text()


def test_checkpoint_failure_returns_error_without_changing_accepted_state(mock_server, tmp_path, monkeypatch):
    server, _record_file = mock_server
    server.state.state_file = tmp_path / "state.json"
    server.state.apply({}, 1)
    original = server.state.state_file.read_bytes()
    def reject_replace(*args):
        raise OSError("disk full")
    monkeypatch.setattr(Path, "replace", reject_replace)
    status, response = request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": "themoviedb", "media_id": "969681",
    }), server.state.session)
    assert status == 503 and response["success"] is False
    assert server.state.subscriptions == {} and server.state.next_subscription == 1
    assert server.state.state_file.read_bytes() == original


def test_checkpoint_corrects_inherited_nas_creation_permissions(tmp_path, monkeypatch):
    original = capture.tempfile.NamedTemporaryFile
    def inherited_acl(*args, **kwargs):
        stream = original(*args, **kwargs)
        capture.os.fchmod(stream.fileno(), 0o770)
        return stream
    monkeypatch.setattr(capture.tempfile, "NamedTemporaryFile", inherited_acl)
    path = tmp_path / "mock.state.json"
    state = capture.CaptureState(tmp_path / "phone.jsonl", "probe-user", "probe-password", state_file=path)
    assert path.stat().st_mode & 0o777 == 0o600
    create(SimpleNamespace(state=state))
    assert path.stat().st_mode & 0o777 == 0o600


def test_cancel_requires_authentication_and_create_ignores_credential_fields(mock_server):
    server, record_file = mock_server
    identifier = create(server)
    assert request(server, "DELETE", f"/api/v1/subscribe/{identifier}")[0] == 401
    assert identifier in server.state.subscriptions
    assert request(server, "PUT", "/api/v1/subscribe/", json.dumps({
        "id": identifier, "name": "修改名称", "password": "never-kept", "token": "not-stored",
    }), server.state.session)[1]["success"]
    assert "password" not in server.state.subscriptions[identifier] and "token" not in server.state.subscriptions[identifier]
    assert "never-kept" not in record_file.read_text() and "not-stored" not in record_file.read_text()
    assert request(server, "DELETE", "/api/v1/subscribe/mock-sub-1", token=server.state.session)[0] == 404


def test_checkpoint_is_bound_to_account_and_invalid_state_is_rejected(tmp_path):
    record, checkpoint = tmp_path / "phone.jsonl", tmp_path / "phone.state.json"
    capture.CaptureState(record, "first-user", "test-password", state_file=checkpoint)
    with pytest.raises(ValueError, match="capture_state_invalid"):
        capture.CaptureState(record, "another-user", "test-password", state_file=checkpoint)
    saved = json.loads(checkpoint.read_text())
    saved["session"] = "not-a-mock-session"
    checkpoint.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="capture_state_invalid"):
        capture.CaptureState(record, "first-user", "test-password", state_file=checkpoint)


def test_concurrent_retry_creates_one_integer_identity(mock_server):
    from concurrent.futures import ThreadPoolExecutor
    server, _record_file = mock_server
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(server), range(2)))
    assert results == [1, 1]
    assert list(server.state.subscriptions) == [1] and server.state.next_subscription == 2


def test_unknown_type_is_rejected_and_never_written_as_semantic_value(mock_server):
    server, record_file = mock_server
    status, _ = request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": "themoviedb", "media_id": "969681", "type": "unrecognized-value",
    }), server.state.session)
    assert status == 422 and server.state.subscriptions == {}
    assert "unrecognized-value" not in record_file.read_text()


@pytest.mark.parametrize("source,identifier,season", [
    ({}, "1", None), ("themoviedb", True, None), ("themoviedb", "not-numeric", None),
    ("themoviedb", "1", ""), ("themoviedb", "1", "-1"), ("themoviedb", "1", True),
])
def test_invalid_identity_never_creates_subscription(mock_server, source, identifier, season):
    server, _record_file = mock_server
    status, _ = request(server, "POST", "/api/v1/subscribe/", json.dumps({
        "media_source": source, "media_id": identifier, "season": season,
    }), server.state.session)
    assert status == 422 and server.state.subscriptions == {}

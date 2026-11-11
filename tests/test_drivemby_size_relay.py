import copy
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os

from fastapi.testclient import TestClient
import httpx
import pytest

from app.contracts.strm import redirect_signature
from app.services.drivemby_size_relay import (
    MAX_EVIDENCE_AGE, MAX_JSON, MAX_WIRE, SizePolicy, SizeRelayError, create_app as create_relay_app, sha,
)


from relay_policy_fixture import source


def create_app(policy, **kwargs):
    return create_relay_app(source(policy), **kwargs)


TOKEN = "fixture-agent-token-never-production"
KEY = b"relay-test-key-32-bytes-at-least!!"
NOW = 1792156200


@pytest.fixture
def sample(tmp_path, request):
    root = tmp_path / "media"
    root.mkdir()
    key = tmp_path / "signing.key"
    key.write_bytes(KEY)
    identity = tmp_path / "agent.json"
    identity.write_text(json.dumps({"agentId": "fixture-agent", "driveAccountId": "fixture-source", "token": TOKEN}))
    entries, nodes = [], []
    for i in range(getattr(request, "param", 3)):
        ref = f"电影/Fixture{i}/video.strm"
        file = root / ref
        file.parent.mkdir(parents=True)
        path, pc, drive = f"/Videos/{i}.mkv", f"pickcode{i}", "cloud-drive"
        sig = redirect_signature(path, pc, drive, KEY)
        raw = f"http://nas:11580/redirect?path={path}&pickcode={pc}&driveId={drive}&sig={sig}".encode()
        file.write_bytes(raw)
        os.utime(file, (NOW - 100, NOW - 100))
        entries.append({"ref": ref, "strm_sha256": sha(raw), "cloud_identity_digest": sha((drive + "\x00" + pc).encode()), "strm_size_bytes": len(raw), "video_size_bytes": 45143006536 + i, "mtime": NOW - 100})
        nodes.append({"ref": ref, "name": "video.strm", "parentRef": ref.rsplit("/", 1)[0], "size": len(raw), "mtime": NOW - 100, "isDir": False, "futureMetadata": {"keep": True}})
    manifest = {"schema": 1, "enabled": True, "agent_id": "fixture-agent", "drive_account_id": "fixture-source", "agent_token_sha256": sha(TOKEN.encode()), "observed_at": datetime.fromtimestamp(NOW - 60, timezone.utc).isoformat(), "expires_at": datetime.fromtimestamp(NOW + 86400, timezone.utc).isoformat(), "entries": entries}
    policy = SizePolicy(manifest, root, identity, key, clock=lambda: NOW)
    return policy, nodes, manifest


@pytest.mark.parametrize("path,field", [("/agent/v1/changes", "upserts"), ("/agent/v1/snapshot/batch", "items")])
@pytest.mark.parametrize("compressed", [False, True])
def test_changes_and_snapshot_preserve_every_field_except_certified_sizes(sample, path, field, compressed):
    policy, nodes, _ = sample
    other = {"ref": "动漫/沧元图/S01E99.strm", "size": 397, "isDir": False}
    original = {field: nodes + [other], "epoch": 12345678901234567, "deletes": ["电影/Removed"], "unknown": "preserve"}
    raw = json.dumps(original, ensure_ascii=False, indent=2).encode()
    raw = gzip.compress(raw) if compressed else raw
    result, count = policy.rewrite(path, raw, "gzip" if compressed else "")
    actual = json.loads(gzip.decompress(result) if compressed else result)
    expected = copy.deepcopy(original)
    for node in expected[field][:3]:
        node["size"] = policy.entries[node["ref"]].video_size_bytes
    assert actual == expected and count == 3
    assert actual[field][-1]["size"] == 397
    assert all(policy.root.joinpath(n["ref"]).stat().st_size == n["size"] for n in nodes)


def test_non_targets_and_already_correct_values_preserve_exact_wire_bytes(sample):
    policy, nodes, _ = sample
    for node in nodes:
        node["size"] = policy.entries[node["ref"]].video_size_bytes
    raw = json.dumps({"upserts": nodes, "deletes": ["电影/Unrelated"]}, indent=3).encode()
    for value, encoding in [(raw, ""), (gzip.compress(raw), "gzip")]:
        assert policy.rewrite("/agent/v1/changes", value, encoding) == (value, 0)
    other = b'{ "upserts" : [{"ref":"other","size":397}], "deletes":[] }'
    zipped = gzip.compress(other)
    assert policy.rewrite("/agent/v1/changes", zipped, "gzip") == (zipped, 0)
    assert policy.rewrite("/agent/v1/heartbeat", other) == (other, 0)


@pytest.mark.parametrize("mutate", [
    lambda n: n.update(size=999999), lambda n: n.update(size=True),
    lambda n: n.update(size=1.5), lambda n: n.pop("size"),
    lambda n: n.update(mtime=0), lambda n: n.update(isDir=True),
    lambda n: n.update(parentRef="wrong"), lambda n: n.update(name="wrong"),
])
def test_changed_protected_node_is_blocked_before_forwarding(sample, mutate):
    policy, nodes, _ = sample
    mutate(nodes[0])
    with pytest.raises(SizeRelayError, match="protected_node_changed"):
        policy.rewrite("/agent/v1/changes", json.dumps({"upserts": nodes}).encode())


def test_duplicate_keys_refs_and_gzip_bombs_cannot_bypass_policy(sample):
    policy, nodes, _ = sample
    for raw in [b'{"upserts":[],"upserts":[]}', json.dumps({"upserts": [nodes[0], nodes[0]]}).encode()]:
        with pytest.raises(SizeRelayError):
            policy.rewrite("/agent/v1/changes", raw)
    with pytest.raises(SizeRelayError):
        policy.rewrite("/agent/v1/changes", gzip.compress(b"x" * (MAX_JSON + 1)), "gzip")
    with pytest.raises(SizeRelayError):
        policy.rewrite("/agent/v1/changes", b"x" * (MAX_WIRE + 1))
    for raw in [gzip.compress(b'{}') + gzip.compress(b'{}'), b"not-gzip"]:
        with pytest.raises(SizeRelayError):
            policy.rewrite("/agent/v1/changes", raw, "gzip")


@pytest.mark.parametrize("action", ["contents", "symlink", "key", "mtime", "expired"])
def test_stale_evidence_blocks_snapshot_begin_batch_and_commit(sample, tmp_path, action):
    policy, nodes, _ = sample
    file = policy.root / nodes[0]["ref"]
    if action == "contents":
        file.write_text("new-cloud-object")
    elif action == "symlink":
        other = tmp_path / "outside"
        other.write_text("PRIVATE-OUTSIDE")
        file.unlink()
        file.symlink_to(other)
    elif action == "key":
        policy.key_file.write_bytes(b"other-key" * 8)
    elif action == "mtime":
        os.utime(file, (NOW, NOW))
    else:
        policy.clock = lambda: NOW + 86401
    for path in ["/agent/v1/snapshot/begin", "/agent/v1/snapshot/batch", "/agent/v1/snapshot/commit"]:
        with pytest.raises(ValueError):
            policy.rewrite(path, json.dumps({"items": nodes}).encode())


@pytest.mark.parametrize("change", ["token", "agentId", "driveAccountId"])
def test_rotated_credentials_or_rebound_source_do_not_reuse_old_video_sizes(sample, change):
    policy, _, _ = sample
    value = json.loads(policy.identity_file.read_text())
    value[change] = "different-private-account"
    policy.identity_file.write_text(json.dumps(value))
    with pytest.raises(SizeRelayError, match="agent_binding_changed"):
        policy.identity("Bearer " + TOKEN)


def test_bad_manifest_cannot_expand_scope_or_accept_unbounded_size(sample):
    policy, _, manifest = sample
    for bad in [dict(manifest, entries=manifest["entries"] * 2), dict(manifest, expires_at=datetime.fromtimestamp(NOW + MAX_EVIDENCE_AGE + 1, timezone.utc).isoformat())]:
        with pytest.raises(SizeRelayError, match="invalid_manifest"):
            SizePolicy(bad, policy.root, policy.identity_file, policy.key_file)
    for size in [True, -1, 0, 1 << 63]:
        bad = copy.deepcopy(manifest)
        bad["entries"][0]["video_size_bytes"] = size
        with pytest.raises(SizeRelayError):
            SizePolicy(bad, policy.root, policy.identity_file, policy.key_file)


def test_http_relay_authentication_redirects_and_rate_limit_are_preserved(sample, caplog):
    policy, nodes, _ = sample
    calls = []
    def upstream(req):
        calls.append(req)
        assert req.url.host == "drivemby.com" and req.url.scheme == "https"
        assert req.headers["authorization"] == "Bearer " + TOKEN
        assert req.headers["accept-encoding"] == "identity"
        assert "x-emby-token" not in req.headers and "x-discard" not in req.headers
        assert json.loads(req.content)["upserts"][0]["size"] == policy.entries[nodes[0]["ref"]].video_size_bytes
        return httpx.Response(429, headers={"Retry-After": "45"}, stream=httpx.ByteStream(b'{"error":"rate_limited"}'))
    app = create_app(policy, transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        url = "/agent/v1/changes"
        response = client.post(url, json={"upserts": nodes}, headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 409 and not calls
        response = client.post(url, json={"upserts": nodes}, headers={"Authorization": "Bearer " + TOKEN, "Connection": "X-Discard", "X-Discard": "remove"})
        assert response.status_code == 429 and response.headers["Retry-After"] == "45"
        assert response.content == b'{"error":"rate_limited"}' and len(calls) == 1
        assert client.get("/healthz").json()["scope_count"] == 3
        assert client.post("/agent/v1/changes?url=https://other", json={}).status_code == 400
        assert client.get("/agent/v1/changes").status_code == 405
        assert TOKEN not in caplog.text


def test_unavailable_upstream_or_stale_file_never_falls_back_to_direct_or_retries(sample):
    policy, nodes, _ = sample
    calls = []
    def unavailable(req):
        calls.append(req)
        raise httpx.ConnectError("private-token-or-url")
    with TestClient(create_app(policy, transport=httpx.MockTransport(unavailable))) as client:
        response = client.post("/agent/v1/changes", json={"upserts": nodes}, headers={"Authorization": "Bearer " + TOKEN})
        assert response.status_code == 502 and len(calls) == 1
        assert "private-token" not in response.text
        (policy.root / nodes[0]["ref"]).write_text("changed")
        assert client.get("/healthz").status_code == 503
        assert client.post("/agent/v1/snapshot/begin", content=b'{}', headers={"Authorization": "Bearer " + TOKEN}).status_code == 409
        assert len(calls) == 1


def test_raw_gzip_responses_are_not_double_decoded_and_redirects_are_not_followed(sample):
    policy, _, _ = sample
    raw = gzip.compress(b'{"ok":true}')
    calls = []
    def upstream(req):
        calls.append(req)
        return httpx.Response(307, headers={"Content-Encoding": "gzip", "Location": "https://other.example/"}, stream=httpx.ByteStream(raw))
    with TestClient(create_app(policy, transport=httpx.MockTransport(upstream))) as client:
        response = client.post("/agent/v1/heartbeat", content=b'{}', headers={"Authorization": "Bearer " + TOKEN}, follow_redirects=False)
        assert response.status_code == 307 and response.headers["Location"] == "https://other.example/"
        assert response.json() == {"ok": True} and len(calls) == 1


def test_service_import_does_not_load_mediaauto_runtime_or_credentials():
    import subprocess
    import sys
    subprocess.run([sys.executable, "-c", "import sys; import app.services.drivemby_size_relay; assert not any(n in sys.modules for n in ['app.config','app.runtime','app.main'])"], check=True, capture_output=True, timeout=120)


def test_digest_matches_regular_sha256():
    assert sha(b"a") == hashlib.sha256(b"a").hexdigest()


@pytest.mark.parametrize("sample", [4], indirect=True)
def test_preserves_all_four_previously_verified_movies_in_the_same_batch(sample):
    policy, nodes, _ = sample
    policy.identity("Bearer " + TOKEN)
    raw = json.dumps({"upserts": nodes, "deletes": []}).encode()
    rewritten, count = policy.rewrite("/agent/v1/changes", raw)
    assert count == 4
    assert all(n["size"] == policy.entries[n["ref"]].video_size_bytes for n in json.loads(rewritten)["upserts"])


def test_unrelated_changes_continue_when_three_file_evidence_expires(sample):
    policy, nodes, _ = sample
    policy.clock = lambda: NOW + 86401
    for raw in [b'{ "upserts": [{"ref":"unrelated","size":9}], "deletes": [] }', b'{"deletes":["unrelated"]}']:
        assert policy.rewrite("/agent/v1/changes", raw) == (raw, 0)
    with pytest.raises(SizeRelayError):
        policy.rewrite("/agent/v1/changes", json.dumps({"upserts": nodes}).encode())


@pytest.mark.parametrize("deletes", [["电影/Fixture0/video.strm"], ["电影/Fixture0"], ["电影"], ["duplicate", "duplicate"], "invalid", [False], ["电影/Fixture0/"], ["电影/Fixture0/."], ["/"], ["电影\\Fixture0"], ["电影/../Fixture0"], ["电影/\x7f"]])
def test_protected_or_ambiguous_deletes_are_blocked(sample, deletes):
    policy, _, _ = sample
    with pytest.raises(SizeRelayError):
        policy.rewrite("/agent/v1/changes", json.dumps({"deletes": deletes}).encode())


def test_snapshot_requires_observed_epoch_all_targets_and_cross_batch_uniqueness(sample):
    policy, nodes, _ = sample
    calls = []
    def cloud(req):
        calls.append(req)
        value = {"epoch": 700} if req.url.path.endswith("/begin") else {"ok": True}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))
    with TestClient(create_app(policy, transport=httpx.MockTransport(cloud))) as client:
        headers = {"Authorization": "Bearer " + TOKEN}
        def post(tail, value):
            return client.post("/agent/v1/snapshot/" + tail, json=value, headers=headers)
        assert post("commit", {"epoch": 700}).status_code == 409 and not calls
        assert post("begin", {}).status_code == 200
        assert post("batch", {"epoch": 701, "items": nodes}).status_code == 409
        assert post("batch", {"epoch": 700, "items": nodes[:1]}).status_code == 200
        # The exact retry reuses the successful response without a second upload.
        assert post("batch", {"epoch": 700, "items": nodes[:1]}).status_code == 200
        assert len(calls) == 2
        assert post("commit", {"epoch": 700}).status_code == 409
        assert post("batch", {"epoch": 700, "items": nodes}).status_code == 409
        assert post("batch", {"epoch": 700, "items": nodes[1:]}).status_code == 200
        assert post("commit", {"epoch": 700}).status_code == 200
        assert post("commit", {"epoch": 700}).status_code == 200 and len(calls) == 4


def test_ambiguous_upstream_batch_result_invalidates_epoch_and_never_retries(sample):
    policy, nodes, _ = sample
    calls = []
    def cloud(req):
        calls.append(req)
        if req.url.path.endswith("/begin"):
            return httpx.Response(200, stream=httpx.ByteStream(b'{"epoch":900}'))
        raise httpx.ReadTimeout("private signed URL must not leak")
    with TestClient(create_app(policy, transport=httpx.MockTransport(cloud))) as client:
        headers = {"Authorization": "Bearer " + TOKEN}
        assert client.post("/agent/v1/snapshot/begin", json={}, headers=headers).status_code == 200
        body = {"epoch": 900, "items": nodes}
        assert client.post("/agent/v1/snapshot/batch", json=body, headers=headers).status_code == 502
        assert client.post("/agent/v1/snapshot/batch", json=body, headers=headers).status_code == 409
        assert client.post("/agent/v1/snapshot/commit", json={"epoch":900}, headers=headers).status_code == 409
        assert len(calls) == 2


def test_transformed_body_with_additional_signature_is_not_forwarded(sample):
    policy, nodes, _ = sample
    calls = []
    with TestClient(create_app(policy, transport=httpx.MockTransport(lambda req: calls.append(req)))) as client:
        response = client.post("/agent/v1/changes", json={"upserts": nodes}, headers={"Authorization": "Bearer " + TOKEN, "Content-MD5": "invalid-after-rewrite"})
        assert response.status_code == 409 and response.json()["error"] == "unsupported_body_authentication"
        assert not calls


@pytest.mark.parametrize('sample', [121], indirect=True)
def test_library_scope_and_batches_validate_only_their_files(sample, monkeypatch):
    policy, nodes, manifest = sample
    assert len(policy.entries) == 121
    validated = []
    original = policy.validate_files
    def track(refs=None):
        validated.append(refs)
        return original(refs)
    monkeypatch.setattr(policy, 'validate_files', track)
    subset = nodes[60:70]
    output, changed = policy.rewrite('/agent/v1/snapshot/batch', json.dumps({'items': subset, 'epoch': 9}).encode())
    assert changed == 10
    assert validated == [{n['ref'] for n in subset}]
    assert [n['size'] for n in json.loads(output)['items']] == [manifest['entries'][i]['video_size_bytes'] for i in range(60, 70)]
    # Begin/commit still check the entire evidence boundary, including absent files.
    (policy.root / nodes[0]['ref']).unlink()
    with pytest.raises(ValueError):
        policy.rewrite('/agent/v1/snapshot/commit', b'{"epoch":9}')

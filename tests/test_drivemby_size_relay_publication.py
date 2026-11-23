import asyncio
import fcntl
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from app.contracts.strm import redirect_signature
from app.services.drivemby_size_relay import PolicySource, create_app, sha
from app.services.video_size_publication import SizePublicationError, SizePublicationStore


TOKEN = "dynamic-relay-fixture-token"
KEY = b"dynamic-relay-key-at-least-32-bytes"
NOW = 1_792_156_200


def stamp(value: int) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def fixture(tmp_path: Path, *, count: int = 2, entry_times=None):
    root = tmp_path / "media"
    evidence_dir = tmp_path / "evidence"
    status_dir = tmp_path / "status"
    root.mkdir()
    evidence_dir.mkdir()
    status_dir.mkdir()
    key = tmp_path / "signing.key"
    key.write_bytes(KEY)
    identity = tmp_path / "agent.json"
    identity.write_text(json.dumps({
        "agentId": "fixture-agent",
        "driveAccountId": "fixture-source",
        "token": TOKEN,
    }))
    entries = []
    nodes = []
    for index in range(count):
        ref = f"电影/Fixture{index}/video.strm"
        target = root / ref
        target.parent.mkdir(parents=True)
        path = f"/Videos/{index}.mkv"
        pickcode = f"pickcode{index}"
        drive = "cloud-drive"
        signature = redirect_signature(path, pickcode, drive, KEY)
        raw = (
            f"http://nas:11580/redirect?path={path}&pickcode={pickcode}"
            f"&driveId={drive}&sig={signature}"
        ).encode()
        target.write_bytes(raw)
        os.utime(target, (NOW - 100, NOW - 100))
        entries.append({
            "ref": ref,
            "strm_sha256": sha(raw),
            "cloud_identity_digest": sha((drive + "\x00" + pickcode).encode()),
            "strm_size_bytes": len(raw),
            "video_size_bytes": 40_000_000_000 + index,
            "mtime": NOW - 100,
        })
        nodes.append({
            "ref": ref,
            "name": "video.strm",
            "parentRef": ref.rsplit("/", 1)[0],
            "size": len(raw),
            "mtime": NOW - 100,
            "isDir": False,
        })
    observed = NOW - 200
    expires = NOW + 3600
    times = entry_times or {
        entry["ref"]: {"observed_at": stamp(observed), "expires_at": stamp(expires)}
        for entry in entries
    }
    relay = {
        "schema": 1,
        "enabled": True,
        "agent_id": "fixture-agent",
        "drive_account_id": "fixture-source",
        "agent_token_sha256": sha(TOKEN.encode()),
        "observed_at": stamp(observed),
        "expires_at": stamp(expires),
        "entries": entries,
        "entry_times": times,
    }
    evidence = {
        **relay,
        "complete": True,
        "scope": "full",
        "issues": [],
        "root": str(root),
        "root_id": "fixture-root",
        "binding_version": 1,
        "job_id": "00000000-0000-0000-0000-000000000001",
        "account_context": {"cloud-drive": "0" * 64},
    }
    store = SizePublicationStore(evidence_dir / "active.json")
    generation = store.prepare(evidence, relay)
    store.activate(generation, None, validate=lambda: None)
    source = PolicySource(
        evidence_dir, status_dir, root, identity, key, clock=lambda: NOW,
    )
    return source, store, evidence, relay, nodes


def headers():
    return {"Authorization": "Bearer " + TOKEN}


def exclusive_lock_is_busy(path: Path) -> bool:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def test_dynamic_health_validates_actual_policy_and_writes_public_ack(tmp_path):
    source, _, _, _, _ = fixture(tmp_path)
    with TestClient(create_app(source)) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    ack_path = source.status_dir / "loaded.json"
    ack = json.loads(ack_path.read_text())
    assert ack == {
        "generation": body["generation"],
        "bundle_sha256": body["bundle_sha256"],
        "pointer_sha256": body["pointer_sha256"],
        "validated_at": stamp(NOW),
        "scope_count": 2,
        "ready": True,
    }
    capability = json.loads((source.status_dir / "capability.json").read_text())
    assert capability == {
        "mode": "directory",
        "generation": body["generation"],
        "bundle_sha256": body["bundle_sha256"],
        "pointer_sha256": body["pointer_sha256"],
        "validated_at": stamp(NOW),
        "scope_count": 2,
        "identity_verified": True,
    }
    assert stat.S_IMODE(ack_path.stat().st_mode) == 0o644
    assert stat.S_IMODE((source.status_dir / "capability.json").stat().st_mode) == 0o644


def test_directory_mode_rejects_legacy_manifest_and_invalid_files_never_ack(tmp_path):
    source, _, _, _, nodes = fixture(tmp_path)
    (source.root / nodes[0]["ref"]).write_text("changed")
    with TestClient(create_app(source)) as client:
        assert client.get("/healthz").status_code == 503
    assert not (source.status_dir / "loaded.json").exists()
    capability = json.loads((source.status_dir / "capability.json").read_text())
    assert capability["mode"] == "directory"
    assert capability["identity_verified"] is True

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / ".publish.lock").write_bytes(b"")
    (legacy / "active.json").write_text(json.dumps({"schema": 1, "enabled": True}))
    legacy_source = PolicySource(
        legacy, source.status_dir, source.root, source.identity_file, source.key_file,
        clock=lambda: NOW,
    )
    with TestClient(create_app(legacy_source)) as client:
        response = client.get("/healthz")
    assert response.status_code == 503


def test_unknown_signed_managed_upsert_waits_for_evidence_but_unmanaged_passes(tmp_path):
    source, _, _, _, _ = fixture(tmp_path, count=1)

    def add(ref: str, drive: str, pickcode: str) -> dict:
        target = source.root / ref
        target.parent.mkdir(parents=True)
        cloud_path = f"/Videos/{pickcode}.mkv"
        signature = redirect_signature(cloud_path, pickcode, drive, KEY)
        raw = (
            f"http://nas:11580/redirect?path={cloud_path}&pickcode={pickcode}"
            f"&driveId={drive}&sig={signature}"
        ).encode()
        target.write_bytes(raw)
        os.utime(target, (NOW - 50, NOW - 50))
        return {
            "ref": ref,
            "name": ref.rsplit("/", 1)[-1],
            "parentRef": ref.rsplit("/", 1)[0],
            "size": len(raw),
            "mtime": NOW - 50,
            "isDir": False,
        }

    managed = add("电影/New/video.strm", "cloud-drive", "managed-pickcode")
    unmanaged = add("其他/External/video.strm", "other-drive", "external-pickcode")
    forwarded = []

    def upstream(request):
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        blocked = client.post(
            "/agent/v1/changes", json={"upserts": [managed]}, headers=headers(),
        )
        assert blocked.status_code == 409
        assert blocked.json() == {"error": "size_evidence_pending"}
        passed = client.post(
            "/agent/v1/changes", json={"upserts": [unmanaged]}, headers=headers(),
        )
        assert passed.status_code == 200
        (source.root / managed["ref"]).unlink()
        assert client.get("/healthz").status_code == 200

    assert forwarded == [{"upserts": [unmanaged]}]


def test_ordinary_non_strm_change_and_delete_do_not_depend_on_media_mount(tmp_path):
    source, _, _, _, _ = fixture(tmp_path, count=1)
    source.root.rename(tmp_path / "offline-media")
    payload = {
        "upserts": [{"ref": "电影/External/info.nfo", "isDir": False, "size": 123}],
        "deletes": ["电影/External/old.nfo"],
    }
    forwarded = []

    def upstream(request):
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        response = client.post("/agent/v1/changes", json=payload, headers=headers())

    assert response.status_code == 200
    assert forwarded == [payload]


def test_health_capability_survives_unknown_managed_file_but_full_ack_does_not(tmp_path):
    source, _, _, _, _ = fixture(tmp_path, count=1)
    ref = "电影/New/video.strm"
    target = source.root / ref
    target.parent.mkdir(parents=True)
    cloud_path, pickcode, drive = "/Videos/new.mkv", "new-pickcode", "cloud-drive"
    signature = redirect_signature(cloud_path, pickcode, drive, KEY)
    target.write_text(
        f"http://nas:11580/redirect?path={cloud_path}&pickcode={pickcode}"
        f"&driveId={drive}&sig={signature}"
    )

    with TestClient(create_app(source)) as client:
        response = client.get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"ready": False, "reason": "evidence_requires_review"}
    assert not (source.status_dir / "loaded.json").exists()
    capability = json.loads((source.status_dir / "capability.json").read_text())
    revision = source.load().revision
    assert capability == {
        "mode": "directory",
        "generation": revision.generation,
        "bundle_sha256": revision.bundle_sha256,
        "pointer_sha256": revision.pointer_sha256,
        "validated_at": stamp(NOW),
        "scope_count": 1,
        "identity_verified": True,
    }


def test_capability_is_not_written_before_agent_identity_is_verified(tmp_path):
    source, _, _, _, _ = fixture(tmp_path, count=1)
    source.identity_file.write_text(json.dumps({
        "agentId": "different-agent",
        "driveAccountId": "fixture-source",
        "token": TOKEN,
    }))

    with TestClient(create_app(source)) as client:
        response = client.get("/healthz")

    assert response.status_code == 503
    assert not (source.status_dir / "capability.json").exists()
    assert not (source.status_dir / "loaded.json").exists()


def test_health_never_reports_ready_when_status_ack_cannot_be_persisted(tmp_path):
    source, _, _, _, _ = fixture(tmp_path)
    source.status_dir.rmdir()
    with TestClient(create_app(source)) as client:
        response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json() == {"ready": False, "reason": "evidence_requires_review"}


def test_each_request_reloads_the_new_generation_without_stale_cache(tmp_path):
    source, store, evidence, relay, nodes = fixture(tmp_path, count=1)
    seen = []

    def upstream(request):
        seen.append(json.loads(request.content)["upserts"][0]["size"])
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        assert client.post("/agent/v1/changes", json={"upserts": nodes}, headers=headers()).status_code == 200
        previous = source.load().revision.pointer_sha256
        evidence2 = json.loads(json.dumps(evidence))
        relay2 = json.loads(json.dumps(relay))
        evidence2["entries"][0]["video_size_bytes"] += 99
        relay2["entries"][0]["video_size_bytes"] += 99
        candidate = store.prepare(evidence2, relay2)
        store.activate(candidate, previous, validate=lambda: None)
        assert client.post("/agent/v1/changes", json={"upserts": nodes}, headers=headers()).status_code == 200
    assert seen == [40_000_000_000, 40_000_000_099]


def test_changes_holds_shared_publication_lock_through_upstream_await(tmp_path):
    source, store, evidence, relay, nodes = fixture(tmp_path, count=1)
    current = source.load().revision.pointer_sha256
    candidate = store.prepare(evidence, relay)
    entered = threading.Event()
    release = threading.Event()

    def upstream(_request):
        entered.set()
        assert release.wait(3)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault(
            "response",
            client.post("/agent/v1/changes", json={"upserts": nodes}, headers=headers()),
        ))
        thread.start()
        assert entered.wait(2)
        assert exclusive_lock_is_busy(source.active_path.parent / ".publish.lock")
        with pytest.raises(SizePublicationError, match="size_publication_busy"):
            store.activate(candidate, current, validate=lambda: None)
        release.set()
        thread.join(3)
        assert result["response"].status_code == 200
    assert not exclusive_lock_is_busy(source.active_path.parent / ".publish.lock")


def test_snapshot_holds_one_lock_until_commit_and_cached_commit_is_generation_bound(tmp_path):
    source, store, evidence, relay, nodes = fixture(tmp_path, count=1)
    current = source.load().revision.pointer_sha256
    candidate = store.prepare(evidence, relay)
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        value = {"epoch": 701} if request.url.path.endswith("/begin") else {"ok": True}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    lock_path = source.active_path.parent / ".publish.lock"
    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        assert client.post("/agent/v1/snapshot/begin", json={}, headers=headers()).status_code == 200
        assert exclusive_lock_is_busy(lock_path)
        with pytest.raises(SizePublicationError, match="size_publication_busy"):
            store.activate(candidate, current, validate=lambda: None)
        assert client.post(
            "/agent/v1/snapshot/batch", json={"epoch": 701, "items": nodes}, headers=headers(),
        ).status_code == 200
        assert exclusive_lock_is_busy(lock_path)
        assert client.post(
            "/agent/v1/snapshot/commit", json={"epoch": 701}, headers=headers(),
        ).status_code == 200
        assert not exclusive_lock_is_busy(lock_path)
        assert client.post(
            "/agent/v1/snapshot/commit", json={"epoch": 701}, headers=headers(),
        ).status_code == 200
        store.activate(candidate, current, validate=lambda: None)
        assert client.post(
            "/agent/v1/snapshot/commit", json={"epoch": 701}, headers=headers(),
        ).status_code == 409
    assert calls == [
        "/agent/v1/snapshot/begin",
        "/agent/v1/snapshot/batch",
        "/agent/v1/snapshot/commit",
    ]


def test_snapshot_commit_keeps_publish_blocked_while_upstream_response_is_pending(tmp_path):
    source, store, evidence, relay, nodes = fixture(tmp_path, count=1)
    current = source.load().revision.pointer_sha256
    candidate = store.prepare(evidence, relay)
    entered = threading.Event()
    release = threading.Event()

    def upstream(request):
        if request.url.path.endswith("/begin"):
            value = {"epoch": 707}
        else:
            if request.url.path.endswith("/commit"):
                entered.set()
                assert release.wait(3)
            value = {"ok": True}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        assert client.post("/agent/v1/snapshot/begin", json={}, headers=headers()).status_code == 200
        assert client.post(
            "/agent/v1/snapshot/batch", json={"epoch": 707, "items": nodes}, headers=headers(),
        ).status_code == 200
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault(
            "response",
            client.post(
                "/agent/v1/snapshot/commit", json={"epoch": 707}, headers=headers(),
            ),
        ))
        thread.start()
        assert entered.wait(2)
        with pytest.raises(SizePublicationError, match="size_publication_busy"):
            store.activate(candidate, current, validate=lambda: None)
        release.set()
        thread.join(3)
        assert result["response"].status_code == 200


def test_snapshot_lease_timeout_releases_lock_and_rejects_old_epoch_after_restart(tmp_path):
    source, _, _, _, nodes = fixture(tmp_path, count=1)

    def upstream(request):
        value = {"epoch": 808} if request.url.path.endswith("/begin") else {"ok": True}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    app = create_app(
        source, transport=httpx.MockTransport(upstream), snapshot_lease_seconds=0.05,
    )
    lock_path = source.active_path.parent / ".publish.lock"
    with TestClient(app) as client:
        assert client.post("/agent/v1/snapshot/begin", json={}, headers=headers()).status_code == 200
        assert exclusive_lock_is_busy(lock_path)
        time.sleep(0.12)
        assert not exclusive_lock_is_busy(lock_path)
        assert client.post(
            "/agent/v1/snapshot/batch", json={"epoch": 808, "items": nodes}, headers=headers(),
        ).status_code == 409
    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as restarted:
        assert restarted.post(
            "/agent/v1/snapshot/commit", json={"epoch": 808}, headers=headers(),
        ).status_code == 409


def test_snapshot_overall_deadline_cancels_an_inflight_commit(tmp_path, monkeypatch):
    source, _, _, _, nodes = fixture(tmp_path, count=1)

    async def upstream(request):
        if request.url.path.endswith("/begin"):
            value = {"epoch": 909}
        else:
            if request.url.path.endswith("/commit"):
                # Expire the real deadline only once the commit is in flight.
                loop = asyncio.get_running_loop()
                clock = loop.time
                with monkeypatch.context() as timer:
                    timer.setattr(loop, "time", lambda: clock() + 120)
                    await asyncio.Event().wait()
            value = {"ok": True}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    lock_path = source.active_path.parent / ".publish.lock"
    with TestClient(create_app(
        source, transport=httpx.MockTransport(upstream), snapshot_lease_seconds=60,
    )) as client:
        assert client.post("/agent/v1/snapshot/begin", json={}, headers=headers()).status_code == 200
        assert client.post(
            "/agent/v1/snapshot/batch", json={"epoch": 909, "items": nodes}, headers=headers(),
        ).status_code == 200
        response = client.post(
            "/agent/v1/snapshot/commit", json={"epoch": 909}, headers=headers(),
        )
        assert response.status_code == 502
        assert response.json() == {"error": "snapshot_lease_expired"}
        assert not exclusive_lock_is_busy(lock_path)
        assert client.post(
            "/agent/v1/snapshot/commit", json={"epoch": 909}, headers=headers(),
        ).status_code == 409


def test_per_entry_expiry_applies_to_only_the_selected_incremental_refs(tmp_path):
    refs = ["电影/Fixture0/video.strm", "电影/Fixture1/video.strm"]
    times = {
        refs[0]: {"observed_at": stamp(NOW - 200), "expires_at": stamp(NOW - 1)},
        refs[1]: {"observed_at": stamp(NOW - 200), "expires_at": stamp(NOW + 3600)},
    }
    source, store, evidence, relay, nodes = fixture(tmp_path)
    evidence["observed_at"] = relay["observed_at"] = stamp(NOW - 300)
    evidence["expires_at"] = relay["expires_at"] = stamp(NOW - 10)
    evidence["entry_times"] = relay["entry_times"] = times
    previous = source.load().revision.pointer_sha256
    candidate = store.prepare(evidence, relay)
    store.activate(candidate, previous, validate=lambda: None)
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    with TestClient(create_app(source, transport=httpx.MockTransport(upstream))) as client:
        assert client.post(
            "/agent/v1/changes", json={"upserts": [nodes[1]]}, headers=headers(),
        ).status_code == 200
        assert client.post(
            "/agent/v1/changes", json={"upserts": [nodes[0]]}, headers=headers(),
        ).status_code == 409
        assert client.get("/healthz").status_code == 503
    assert len(calls) == 1

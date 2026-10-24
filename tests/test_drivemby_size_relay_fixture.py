import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.services.drivemby_size_relay import sha
from app.services.video_size_publication import load_size_publication
from tools.drivemby_size_relay_fixture import (
    MANAGED_DRIVE,
    TOKEN,
    UNMANAGED_DRIVE,
    build_fixture_app,
    prepare,
    write_signed_file,
)
from tools.run_drivemby_size_relay_directory_fixture import (
    MANAGED_REF,
    UNMANAGED_REF,
    evaluate,
)


def authorization() -> dict[str, str]:
    return {"Authorization": "Bearer " + TOKEN}


def nodes(root: Path) -> list[dict]:
    manifest = json.loads((root / "manifest.json").read_text())
    return [
        {
            "ref": entry["ref"],
            "name": entry["ref"].rsplit("/", 1)[1],
            "parentRef": entry["ref"].rsplit("/", 1)[0],
            "size": entry["strm_size_bytes"],
            "mtime": entry["mtime"],
            "isDir": False,
        }
        for entry in manifest["entries"]
    ]


def test_directory_publication_is_the_only_fixture_mode(tmp_path):
    root = tmp_path / "directory-default"
    metadata = prepare(root, protected_files=2)
    assert metadata["mode"] == "directory" and metadata["publication"]
    app, _ = build_fixture_app(root, media_root=root / "media")
    with TestClient(app) as client:
        health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["generation"] == metadata["publication"]["generation"]


def test_directory_prepare_has_one_immutable_generation_and_matching_projections(tmp_path):
    root = tmp_path / "directory"
    metadata = prepare(root, protected_files=3, mode="directory", scan_interval="1s")

    relay = load_size_publication(root / "evidence/active.json", "relay")
    evidence = load_size_publication(root / "evidence/active.json", "evidence")
    assert relay.revision == evidence.revision
    assert metadata["publication"] == {
        "generation": relay.revision.generation,
        "bundle_sha256": relay.revision.bundle_sha256,
        "pointer_sha256": relay.revision.pointer_sha256,
    }
    assert relay.manifest["entries"] == evidence.manifest["entries"]
    assert relay.manifest["entry_times"] == evidence.manifest["entry_times"]
    assert evidence.manifest["account_context"] == {
        MANAGED_DRIVE: sha(b"offline-fixture-account-binding")
    }
    bundles = list((root / "evidence/generations").iterdir())
    assert [path.name for path in bundles] == [relay.revision.generation + ".json"]
    assert list((root / "status").iterdir()) == []
    assert json.loads((root / "agent-data/config.json").read_text())["scanInterval"] == "1s"


def test_directory_fixture_exercises_snapshot_incrementals_ack_and_lock(tmp_path):
    root = tmp_path / "directory"
    prepare(root, protected_files=4, mode="directory")
    app, result = build_fixture_app(root, mode="directory", media_root=root / "media")

    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        revision = load_size_publication(root / "evidence/active.json", "relay").revision
        loaded = json.loads((root / "status/loaded.json").read_text())
        capability = json.loads((root / "status/capability.json").read_text())
        expected_revision = {
            "generation": revision.generation,
            "bundle_sha256": revision.bundle_sha256,
            "pointer_sha256": revision.pointer_sha256,
        }
        assert {key: loaded[key] for key in expected_revision} == expected_revision
        assert {key: capability[key] for key in expected_revision} == expected_revision
        assert loaded["ready"] is True
        assert capability["identity_verified"] is True

        begin = client.post("/agent/v1/snapshot/begin", json={}, headers=authorization())
        assert begin.status_code == 200
        epoch = begin.json()["epoch"]
        protected = nodes(root)
        other_path = root / "media/电影/Other/other.strm"
        other = {
            "ref": "电影/Other/other.strm",
            "name": "other.strm",
            "parentRef": "电影/Other",
            "size": other_path.stat().st_size,
            "mtime": int(other_path.stat().st_mtime),
            "isDir": False,
        }
        for batch in ([*protected[:2], other], protected[2:]):
            response = client.post(
                "/agent/v1/snapshot/batch",
                json={"epoch": epoch, "items": batch},
                headers=authorization(),
            )
            assert response.status_code == 200
        commit = client.post(
            "/agent/v1/snapshot/commit", json={"epoch": epoch}, headers=authorization()
        )
        assert commit.status_code == 200

        unmanaged = write_signed_file(
            root / "media", UNMANAGED_REF, UNMANAGED_DRIVE, "external-new"
        )
        ordinary = client.post(
            "/agent/v1/changes", json={"upserts": [unmanaged]}, headers=authorization()
        )
        assert ordinary.status_code == 200

        managed = write_signed_file(
            root / "media", MANAGED_REF, MANAGED_DRIVE, "managed-new"
        )
        blocked = client.post(
            "/agent/v1/changes", json={"upserts": [managed]}, headers=authorization()
        )
        assert blocked.status_code == 409
        assert blocked.json() == {"error": "size_evidence_pending"}

    assert result["snapshot_committed"] is True
    assert sum(
        event["path"] == "/agent/v1/snapshot/batch" for event in result["requests"]
    ) == 2
    assert result["publication_lock_checks"]
    assert all(check["blocked"] for check in result["publication_lock_checks"])
    cloud_nodes = [node for event in result["requests"] for node in event.get("nodes", [])]
    external = next(node for node in cloud_nodes if node["ref"] == unmanaged["ref"])
    assert external["size"] == unmanaged["size"]
    assert all(node["ref"] != managed["ref"] for node in cloud_nodes)
    assert any(
        request["path"] == "/agent/v1/changes" and request["status"] == 409
        for request in result["relay_requests"]
    )
    report = evaluate(
        root,
        result,
        agent_state={"lastSnapshotAt": 1},
        server_inspect={
            "HostConfig": {"NetworkMode": "none", "PortBindings": None},
            "Mounts": [
                {"Destination": "/fixture", "RW": False},
                {"Destination": "/fixture/status", "RW": True},
            ],
        },
        agent_inspect={"HostConfig": {"NetworkMode": "container:fixture"}},
        blocked_change_seen=True,
    )
    assert report["passed"] is True, report

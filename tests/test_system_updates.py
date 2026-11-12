"""Bounded update requests work across web restarts without Docker privileges."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.system_updates import UpdateEnvelope, UpdateRequest
from app.routes.system_updates import create_router
from app.services.system_updates import SystemUpdates, UpdateConflict, UpdateUnavailable


def bridge_at(path):
    (path / "status").mkdir(parents=True)
    (path / "requests").mkdir()
    envelope = {
        "protocol": 2,
        "heartbeatAt": datetime.now(timezone.utc).isoformat(),
        "status": {
            "available": True,
            "components": [{
                "id": "pansou", "name": "PanSou", "currentVersion": "old",
                "latestVersion": "new", "source": "ghcr.io/fish2018/pansou-web:latest",
                "updateAvailable": True, "canUpdate": True, "automatic": True,
            }],
        },
    }
    (path / "status/current.json").write_text(json.dumps(envelope))
    return SystemUpdates(path), envelope


def test_missing_executor_is_unavailable_without_creating_paths(tmp_path):
    path = tmp_path / "missing"
    service = SystemUpdates(path)
    assert service.status().available is False
    with pytest.raises(UpdateUnavailable):
        service.submit("update", ["pansou"])
    assert not path.exists()


def test_request_survives_web_owner_recreation_and_prevents_duplicate_submit(tmp_path):
    service, _ = bridge_at(tmp_path / "channel")
    accepted = service.submit("update", ["pansou", "pansou"])
    request = UpdateRequest.model_validate_json((service.channel / "requests/request.json").read_text())
    assert request.id == accepted.requestId
    assert request.services == ["pansou"]
    assert request.operation == "update"
    assert request.automatic is None
    restored = SystemUpdates(service.channel)
    assert restored.status().run.id == accepted.requestId
    assert restored.status().run.phase == "queued"
    with pytest.raises(UpdateConflict):
        restored.submit("check")
    assert len(list((service.channel / "requests").iterdir())) == 1


def test_concurrent_producers_publish_exactly_one_request(tmp_path):
    service, _ = bridge_at(tmp_path / "channel")

    def submit():
        try:
            return service.submit("check")
        except UpdateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: submit(), range(2)))
    assert sum(item is not None for item in results) == 1
    assert len(list((service.channel / "requests").iterdir())) == 1


def test_offline_executor_keeps_last_run_visible_but_refuses_writes(tmp_path):
    service, data = bridge_at(tmp_path / "channel")
    data["heartbeatAt"] = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    data["status"]["run"] = {
        "id": "10000000-0000-0000-0000-000000000001", "phase": "restarting",
        "services": ["pansou"], "startedAt": data["heartbeatAt"], "message": "正在重启",
    }
    (service.channel / "status/current.json").write_text(json.dumps(data))
    status = service.status()
    assert status.available is False
    assert status.run.phase == "restarting"
    with pytest.raises(UpdateUnavailable):
        service.submit("check")


@pytest.mark.parametrize("unsafe", ["symlink", "fifo", "too_large", "malformed", "future_protocol"])
def test_invalid_status_cannot_create_an_update(unsafe, tmp_path):
    service, data = bridge_at(tmp_path / "channel")
    path = service.channel / "status/current.json"
    if unsafe == "symlink":
        other = tmp_path / "external.json"
        other.write_text(path.read_text())
        path.unlink()
        path.symlink_to(other)
    elif unsafe == "fifo":
        import os
        path.unlink()
        os.mkfifo(path)
    elif unsafe == "too_large":
        path.write_bytes(b"x" * (service.MAX_STATUS_BYTES + 1))
    elif unsafe == "future_protocol":
        data["protocol"] = 3
        path.write_text(json.dumps(data))
    else:
        path.write_text("not-json")
    assert service.status().available is False
    with pytest.raises(UpdateUnavailable):
        service.submit("check")


def test_unconfigured_component_and_busy_executor_do_not_receive_requests(tmp_path):
    service, data = bridge_at(tmp_path / "channel")
    with pytest.raises(UpdateUnavailable):
        service.submit("update", ["mediaauto"])
    data["status"]["run"] = {
        "id": "10000000-0000-0000-0000-000000000001", "phase": "pulling",
        "services": ["pansou"], "startedAt": data["heartbeatAt"], "message": "正在下载",
    }
    (service.channel / "status/current.json").write_text(json.dumps(data))
    with pytest.raises(UpdateConflict):
        service.submit("update", ["pansou"])
    assert list((service.channel / "requests").iterdir()) == []


def test_routes_reject_unknown_targets_and_return_durable_request_id(tmp_path):
    service, _ = bridge_at(tmp_path / "channel")
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix="/api/v1")
    with TestClient(app) as client:
        assert client.get("/api/v1/system/updates").json()["available"]
        assert client.post("/api/v1/system/updates/run", json={"services": ["arbitrary-container"]}).status_code == 422
        assert client.post("/api/v1/system/updates/run", json={"services": ["pansou"], "command": "anything"}).status_code == 422
        result = client.post("/api/v1/system/updates/run", json={"services": ["pansou"]})
        assert result.status_code == 202
        assert client.get("/api/v1/system/updates").json()["run"]["id"] == result.json()["requestId"]
        assert client.post("/api/v1/system/updates/check").status_code == 409
    UpdateEnvelope.model_validate_json((service.channel / "status/current.json").read_text())


def test_legacy_status_cannot_offer_incomplete_suite_update(tmp_path):
    service, value = bridge_at(tmp_path/'channel')
    value['protocol'] = 1
    value['status']['components'].append({'id':'mediaauto','name':'MediaAuto','currentVersion':'old','source':'legacy','canUpdate':True})
    (service.channel/'status/current.json').write_text(json.dumps(value))
    status = service.status()
    assert status.available
    assert not next(c for c in status.components if c.id=='mediaauto').canUpdate
    with pytest.raises(UpdateUnavailable):service.submit('update',['mediaauto'])


def test_pending_policy_exposes_operation_without_changing_channel_protocol(tmp_path):
    service, original = bridge_at(tmp_path / 'channel')
    accepted = service.submit('policy', automatic=False)
    status = service.status()
    assert status.connected and status.heartbeatAt is not None
    assert status.runDetails.runId == accepted.requestId
    assert status.runDetails.operation == 'policy'
    assert json.loads((service.channel / 'status/current.json').read_text()) == original
    UpdateEnvelope.model_validate_json((service.channel / 'status/current.json').read_bytes())


@pytest.mark.parametrize('invalid', [None, 'other_run', 'future', 'malformed', 'symlink', 'oversize'])
def test_optional_run_details_cannot_replace_run_or_block_updates(tmp_path, invalid):
    from uuid import UUID
    from app.contracts.system_updates import UpdateRunDetails
    service, value = bridge_at(tmp_path / 'channel')
    value['status']['run'] = {
        'id': '10000000-0000-0000-0000-000000000001', 'phase': 'failed', 'services': ['pansou'],
        'startedAt': value['heartbeatAt'], 'steps': [{'service': 'pansou', 'message': 'password=private-message'}],
    }
    (service.channel / 'status/current.json').write_text(json.dumps(value))
    details = UpdateRunDetails(runId=value['status']['run']['id'], operation='update', phase='failed',
                               updatedAt=value['heartbeatAt'], failure={'code': 'verification_failed',
                               'message': 'password=private-reason', 'phase': 'validating', 'service': 'pansou'})
    path = service.channel / 'status/run-details.json'
    if invalid == 'other_run':
        details.runId = UUID('20000000-0000-0000-0000-000000000002')
    if invalid == 'future':
        details.updatedAt = datetime.now(timezone.utc) + timedelta(hours=1)
    if invalid == 'symlink':
        target = tmp_path / 'outside.json'
        target.write_text(details.model_dump_json())
        path.symlink_to(target)
    else:
        path.write_text('invalid' if invalid == 'malformed' else 'x' * 8193 if invalid == 'oversize' else details.model_dump_json())
    status = service.status()
    assert status.available and status.connected
    assert str(status.run.id) == value['status']['run']['id']
    assert 'private-message' not in status.run.steps[0].message
    if invalid is None:
        assert status.runDetails.failure.code == 'verification_failed'
        assert 'private-reason' not in status.runDetails.failure.message
    else:
        assert status.runDetails is None

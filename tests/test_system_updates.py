"""Bounded update requests work across web restarts without Docker privileges."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.system_updates import SUITE_UPDATE_SERVICES, UpdateEnvelope, UpdateRequest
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


def automation_at(service, envelope, enabled=False):
    metadata = {'schemaVersion': 1, 'heartbeatAt': envelope['heartbeatAt'], 'suiteAutomatic': enabled}
    (service.channel / 'status/automatic-policy.json').write_text(json.dumps(metadata))


@pytest.mark.parametrize('enabled', [False, True])
def test_suite_policy_projection_preserves_the_v2_envelope(tmp_path, enabled):
    service, envelope = bridge_at(tmp_path / 'channel')
    automation_at(service, envelope, enabled)
    assert service.status().suiteAutomatic is enabled
    raw = json.loads((service.channel / 'status/current.json').read_bytes())
    assert raw == envelope and 'suiteAutomatic' not in raw['status']


@pytest.mark.parametrize('metadata', ['missing', 'stale', 'malformed', 'future_schema'])
def test_old_or_untrusted_policy_metadata_keeps_legacy_controls_working(tmp_path, metadata):
    service, envelope = bridge_at(tmp_path / 'channel')
    path = service.channel / 'status/automatic-policy.json'
    if metadata != 'missing':
        value = {'schemaVersion': 2 if metadata == 'future_schema' else 1,
                 'heartbeatAt': (datetime.fromisoformat(envelope['heartbeatAt']) - timedelta(seconds=10)).isoformat()
                 if metadata == 'stale' else envelope['heartbeatAt'],
                 'suiteAutomatic': True}
        path.write_text('invalid' if metadata == 'malformed' else json.dumps(value))
    status = service.status()
    assert status.available and status.connected and status.suiteAutomatic is None
    with pytest.raises(UpdateUnavailable, match='尚不支持'):
        service.submit('policy', sorted(SUITE_UPDATE_SERVICES), automatic=True)
    assert not (service.channel / 'requests/request.json').exists()
    service.submit('policy', automatic=False)
    request = json.loads((service.channel / 'requests/request.json').read_bytes())
    assert request['services'] == [] and request['automatic'] is False


def test_policy_projection_rechecks_an_envelope_when_the_owner_is_publishing(tmp_path, monkeypatch):
    import app.services.system_updates as module
    service, envelope = bridge_at(tmp_path / 'channel')
    latest = {**envelope, 'heartbeatAt': (datetime.fromisoformat(envelope['heartbeatAt']) + timedelta(seconds=1)).isoformat()}
    automation_at(service, latest, True)
    original = module.read_channel_file
    reads = []
    def read(directory, name, limit):
        if name == 'current.json':
            reads.append(name)
            return json.dumps(envelope if len(reads) <= 2 else latest).encode()
        return original(directory, name, limit)
    monkeypatch.setattr(module, 'read_channel_file', read)
    assert service.status().suiteAutomatic is True
    assert len(reads) == 3


@pytest.mark.parametrize(('target', 'enabled'), [(None, False), ('pansou', True), ('suite', False), ('suite', True)])
def test_policy_route_queues_independent_scopes_without_new_mailbox_fields(tmp_path, target, enabled):
    service, envelope = bridge_at(tmp_path / 'channel')
    automation_at(service, envelope)
    app = FastAPI(); app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix='/api/v1')
    payload = {'automatic': enabled, **({'target': target} if target else {})}
    with TestClient(app) as client:
        response = client.put('/api/v1/system/updates/policy', json=payload)
    assert response.status_code == 202
    request = json.loads((service.channel / 'requests/request.json').read_bytes())
    assert set(request) == {'id', 'operation', 'services', 'automatic', 'createdAt'}
    assert set(request['services']) == (SUITE_UPDATE_SERVICES if target == 'suite' else set())
    assert request['automatic'] is enabled and request['operation'] == 'policy'
    assert UpdateRequest.model_validate(request).id.hex == response.json()['requestId'].replace('-', '')


@pytest.mark.parametrize('target', ['drivemby-agent', 'automedia', 'update-controller'])
def test_policy_cannot_enable_agent_or_individual_suite_components(tmp_path, target):
    service, envelope = bridge_at(tmp_path / 'channel')
    automation_at(service, envelope)
    app = FastAPI(); app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix='/api/v1')
    with TestClient(app) as client:
        assert client.put('/api/v1/system/updates/policy', json={'target': target, 'automatic': True}).status_code == 422
    assert not (service.channel / 'requests/request.json').exists()


def test_policy_receipt_cannot_be_reused_for_a_different_scope(tmp_path):
    from uuid import uuid4
    service, envelope = bridge_at(tmp_path / 'channel')
    automation_at(service, envelope)
    identifier = uuid4()
    service.submit('policy', automatic=True, request_id=identifier)
    with pytest.raises(UpdateConflict):
        service.submit('policy', sorted(SUITE_UPDATE_SERVICES), automatic=True, request_id=identifier)
    assert json.loads((service.channel / 'requests/request.json').read_bytes())['services'] == []


@pytest.mark.parametrize('services', [
    ['pansou'], ['drivemby-agent'], ['drivemby-size-relay'], ['update-controller'],
    ['automedia', 'automedia', 'update-controller'], [*sorted(SUITE_UPDATE_SERVICES), 'pansou'],
])
def test_policy_mailbox_rejects_partial_or_mixed_suite_scopes(services):
    from uuid import uuid4
    with pytest.raises(ValueError, match='invalid_update_operation'):
        UpdateRequest(id=uuid4(), operation='policy', services=services, automatic=True, createdAt=datetime.now(timezone.utc))


def test_missing_executor_is_unavailable_without_creating_paths(tmp_path):
    path = tmp_path / "missing"
    service = SystemUpdates(path)
    assert service.status().available is False
    with pytest.raises(UpdateUnavailable):
        service.submit("update", ["pansou"])
    assert not path.exists()


def test_legacy_agent_component_is_not_a_managed_update_target(tmp_path):
    service, data = bridge_at(tmp_path / 'channel')
    data['status']['components'].append({
        'id': 'drivemby-agent', 'name': 'Agent', 'currentVersion': 'v0.3.5',
        'source': 'official:latest', 'canUpdate': True, 'automatic': True,
    })
    data['status']['run'] = {'id': '10000000-0000-0000-0000-000000000001',
        'phase': 'succeeded', 'services': ['drivemby-agent'], 'startedAt': data['heartbeatAt']}
    (service.channel / 'status/current.json').write_text(json.dumps(data))
    status = service.status()
    assert [item.id for item in status.components] == ['pansou']
    assert status.run.services == ['drivemby-agent']
    with pytest.raises(UpdateUnavailable):
        service.submit('update', ['drivemby-agent'])
    assert not (service.channel / 'requests/request.json').exists()


@pytest.mark.parametrize('selected', [['drivemby-agent'], ['automedia', 'drivemby-agent'], ['mediaauto']])
def test_update_route_rejects_agent_selection_before_queueing(tmp_path, selected):
    service, _ = bridge_at(tmp_path / 'channel')
    app = FastAPI(); app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix='/api/v1')
    with TestClient(app) as client:
        response = client.post('/api/v1/system/updates/run', json={'services': selected})
    assert response.status_code == 422
    assert not (service.channel / 'requests/request.json').exists()


def test_legacy_mediaauto_service_id_is_normalized_on_read(tmp_path):
    from uuid import UUID

    service, data = bridge_at(tmp_path / 'channel')
    run_id = '10000000-0000-0000-0000-000000000042'
    data['status']['components'].append({
        'id': 'mediaauto', 'name': 'MediaAuto', 'currentVersion': 'v4.0.38',
        'latestVersion': 'v4.0.39', 'source': 'ghcr.io/loochenx/automedia@sha256:' + 'a' * 64,
        'updateAvailable': True, 'canUpdate': True, 'automatic': False,
    })
    data['status']['run'] = {
        'id': run_id, 'phase': 'failed', 'services': ['mediaauto'],
        'startedAt': data['heartbeatAt'], 'steps': [{'service': 'mediaauto', 'state': 'failed'}],
    }
    (service.channel / 'status/current.json').write_text(json.dumps(data))
    (service.channel / 'status/run-details.json').write_text(json.dumps({
        'schemaVersion': 1, 'runId': run_id, 'operation': 'update', 'phase': 'failed',
        'updatedAt': data['heartbeatAt'],
        'failure': {'code': 'update_failed', 'message': 'failed', 'phase': 'updating', 'service': 'mediaauto'},
    }))
    history_id = '10000000-0000-0000-0000-000000000043'
    (service.channel / 'status/request-history.json').write_text(json.dumps([{
        'operation': 'update',
        'run': {'id': history_id, 'phase': 'succeeded', 'services': ['mediaauto'], 'startedAt': data['heartbeatAt']},
    }]))

    status = service.status()
    assert status.available and status.connected
    main_component = next(item for item in status.components if item.id == 'automedia')
    assert main_component.name == 'AutoMedia'
    assert status.run.services == ['automedia']
    assert status.run.steps[0].service == 'automedia'
    assert status.runDetails.failure.service == 'automedia'
    receipt = service.request_status(UUID(history_id))
    assert receipt.state == 'finished' and receipt.run.services == ['automedia']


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
        service.submit("update", ["automedia"])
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
    value['status']['components'].append({'id':'automedia','name':'Legacy display name','currentVersion':'old','source':'legacy','canUpdate':True})
    (service.channel/'status/current.json').write_text(json.dumps(value))
    status = service.status()
    assert status.available
    component = next(c for c in status.components if c.id == 'automedia')
    assert component.name == 'AutoMedia'
    assert not component.canUpdate
    with pytest.raises(UpdateUnavailable):service.submit('update',['automedia'])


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


def test_unknown_intent_is_cancelled_before_a_delayed_submission(tmp_path):
    from uuid import uuid4
    service, _ = bridge_at(tmp_path / 'channel')
    identifier = uuid4()
    assert service.request_status(identifier).state == 'not_received'
    with pytest.raises(UpdateConflict):
        service.submit('check', request_id=identifier)
    assert not (service.channel / 'requests/request.json').exists()


def test_same_intent_never_executes_twice_and_payload_cannot_change(tmp_path):
    from uuid import uuid4
    service, data = bridge_at(tmp_path / 'channel')
    identifier = uuid4()
    assert service.submit('check', request_id=identifier).requestId == identifier
    assert service.submit('check', request_id=identifier).requestId == identifier
    assert service.request_status(identifier).state == 'accepted'
    with pytest.raises(UpdateConflict):
        service.submit('policy', automatic=True, request_id=identifier)
    (service.channel / 'requests/request.json').unlink()
    # After the result is superseded, the receipt still prevents another write.
    assert service.submit('check', request_id=identifier).requestId == identifier
    assert not (service.channel / 'requests/request.json').exists()


def test_receipt_resolves_a_finished_run_after_latest_status_changes(tmp_path):
    from uuid import uuid4
    service, data = bridge_at(tmp_path / 'channel')
    identifier = uuid4()
    run = {'id': str(identifier), 'phase': 'succeeded', 'services': [], 'startedAt': data['heartbeatAt']}
    (service.channel / 'status/request-history.json').write_text(json.dumps([{'run': run, 'operation': 'check'}]))
    receipt = service.request_status(identifier)
    assert receipt.state == 'finished' and receipt.run.id == identifier and receipt.operation == 'check'


def test_submission_and_resolution_are_serialized(tmp_path):
    from threading import Barrier
    from uuid import uuid4
    service, _ = bridge_at(tmp_path / 'channel')
    identifier, barrier = uuid4(), Barrier(2)
    def submit():
        barrier.wait()
        try: return service.submit('check', request_id=identifier)
        except UpdateConflict: return None
    def resolve():
        barrier.wait()
        return service.request_status(identifier)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sent, read = pool.submit(submit), pool.submit(resolve)
        sent, read = sent.result(), read.result()
    if read.state == 'not_received':
        assert sent is None
        assert not (service.channel / 'requests/request.json').exists()
    else:
        assert sent.requestId == identifier and read.run.id == identifier


def test_receipt_route_validates_uuid_and_uses_client_identity(tmp_path):
    from uuid import uuid4
    service, _ = bridge_at(tmp_path / 'channel')
    app = FastAPI(); app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix='/api/v1')
    with TestClient(app) as client:
        assert client.post('/api/v1/system/updates/check', headers={'X-Update-Request-ID': 'invalid'}).status_code == 422
        identifier = str(uuid4())
        assert client.post('/api/v1/system/updates/check', headers={'X-Update-Request-ID': identifier}).json()['requestId'] == identifier
        receipt = client.post(f'/api/v1/system/updates/requests/{identifier}/resolve').json()
        assert receipt['state'] == 'accepted' and receipt['requestId'] == identifier


def test_legacy_capability_file_allows_automation_but_not_channel_switching(tmp_path):
    service, envelope = bridge_at(tmp_path / 'channel')
    automation_at(service, envelope)
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(system_updates=service)), prefix='/api/v1')
    path = '/api/v1/system/updates/policy'
    payload = {'target': 'suite', 'automatic': False}
    metadata_path = service.channel / 'status/automatic-policy.json'
    meta = json.loads(metadata_path.read_text())
    metadata_path.write_text(json.dumps(dict(meta, releaseChannel='beta')))
    with TestClient(app) as client:
        assert 'releaseChannel' not in client.get('/api/v1/system/updates').json()
        assert client.put(path, json=dict(payload, channel='beta')).status_code == 422
        assert client.put(path, json=payload).status_code == 202
    message = UpdateRequest.model_validate_json((service.channel / 'requests/request.json').read_bytes())
    assert message.channel is None and set(message.services) == SUITE_UPDATE_SERVICES


def test_compacted_receipt_still_blocks_late_submission(tmp_path):
    import os
    from uuid import uuid4

    service, _ = bridge_at(tmp_path / "channel")
    request_id = uuid4()
    assert service.request_status(request_id).state == "not_received"
    directory = service.channel / "requests" / ".receipts"
    receipt = directory / f"{request_id}.json"
    for path in (receipt, directory / ".lock"):
        os.utime(path, (1, 1))
    with pytest.raises(UpdateConflict):
        service.submit("check", request_id=request_id)
    assert not receipt.exists()
    assert not (directory.parent / "request.json").exists()
    assert service.request_status(request_id).state == "not_received"


def test_install_route_requires_the_displayed_plan_and_ignores_stale_owner_metadata(tmp_path):
    service, envelope = bridge_at(tmp_path / "channel")
    directory = service.channel / "status"
    envelope["status"]["components"] = [{"id": "automedia", "name": "AutoMedia", "currentVersion": "v4.0.44",
                                        "source": "stable", "method": "web", "canUpdate": True, "updateAvailable": True}]
    (directory / "current.json").write_text(json.dumps(envelope))
    path = directory / "install-context.json"
    token = "a" * 64
    path.write_text(json.dumps({"heartbeatAt": envelope["heartbeatAt"], "planToken": token}))
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(system_updates=service)))
    body = {"services": ["automedia"], "planToken": token}
    with TestClient(app) as client:
        assert client.get("/system/updates").json()["planToken"] == token
        rejected = client.post("/system/updates/run", json=dict(body, planToken="b" * 64))
        assert rejected.status_code == 409 and "安装预览" in rejected.json()["detail"]
        mailbox = service.channel / "requests/request.json"
        assert not mailbox.exists()
        assert client.post("/system/updates/run", json=body).status_code == 202
        assert json.loads(mailbox.read_text())["planToken"] == token
        mailbox.unlink()
        old = datetime.fromisoformat(envelope["heartbeatAt"]) - timedelta(minutes=2)
        path.write_text(json.dumps({"heartbeatAt": old.isoformat(), "planToken": token}))
        assert "planToken" not in client.get("/system/updates").json()
        assert client.post("/system/updates/run", json={"services": ["automedia"]}).status_code == 202
        assert "planToken" not in json.loads(mailbox.read_text())


def test_diagnostic_export_uses_terminal_history_and_cannot_create_a_receipt(tmp_path):
    from uuid import uuid4

    service, envelope = bridge_at(tmp_path / "channel")
    key = str(uuid4())
    started = envelope["heartbeatAt"]
    envelope["status"]["run"] = {"id": key, "phase": "restarting", "services": ["automedia"], "startedAt": started}
    (service.channel / "status/current.json").write_text(json.dumps(envelope))
    recorded = {**envelope["status"]["run"], "phase": "failed", "finishedAt": started, "message": "secret=private"}
    (service.channel / "status/request-history.json").write_text(json.dumps([{
        "run": {**recorded, "steps": [{"service": "automedia", "state": "recovered", "message": "https://115.com/s/private"}]},
        "operation": "update", "failure": {"stage": "validating", "code": "code_release_health_failed"},
    }]))
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(system_updates=service)))
    with TestClient(app) as client:
        result = client.get(f"/system/updates/requests/{key}/diagnostics?download=true")
        assert result.status_code == 200 and "attachment" in result.headers["content-disposition"]
        assert result.json()["id"] == key
        assert [row["state"] for row in result.json()["entries"]] == ["queued", "failed", "recovered"]
        assert "private" not in result.text
        assert client.get(f"/system/updates/requests/{uuid4()}/diagnostics").status_code == 404
    assert not list((service.channel / "requests").iterdir())


def test_status_reports_native_image_from_packaged_manifest_only(tmp_path, monkeypatch):
    from app.services.system_updates import SystemUpdates
    updates = SystemUpdates(tmp_path / "empty-channel")
    manifest = tmp_path / "image.json"
    monkeypatch.setattr(SystemUpdates, "IMAGE_RELEASE", manifest)
    assert updates.status().nativeImageVersion is None
    manifest.write_text('{"schema":1,"version":"6.3.4"}')
    assert updates.status().nativeImageVersion == "v6.3.4"
    manifest.write_text('{"schema":1,"version":"latest"}')
    assert updates.status().nativeImageVersion is None
    manifest.write_text("{}" * 10000)
    assert updates.status().nativeImageVersion is None

from app.job_center.commands import JobCommands
import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

import app.job_center.video_size_maintenance as maintenance_jobs
from app.application.asset_inventory import catalog_transaction, register_root, scan_root
from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.db import CloudDriveRepo, Database
from app.job_center import JobCenter, _JobDeferred
from app.job_center.constants import _CancelledAtCheckpoint
from app.job_center.read_model import JobReadModel
from app.job_center.video_size_maintenance import active_report, evidence_path
from app.job_center.video_size_jobs import credential_digest, report_path
from app.pipeline_store import iso, utcnow
from app.routes.jobs import create_router as jobs_router
from app.services.drivemby_size_relay import PolicySource, create_app
from app.services.video_size_maintenance import VideoSizeMaintenanceError
from app.services.video_size_publication import (
    SizePublicationError, SizePublicationStore, load_size_publication,
    publication_read_lock,
)
from app.services.video_size_state import VideoSizeState

KEY = b'maintenance-jobs-test-signing-key-32'
TOKEN = 'fixture-private-agent-token'


@pytest.fixture
def setup(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / 'jobs.sqlite', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA journal_mode=WAL')
    Database.run_migrations(conn)
    root = tmp_path / 'media'
    (root / '电影').mkdir(parents=True)
    sig = redirect_signature('/Media/a.mkv', 'pick1', 'drive1', KEY)
    file = root / '电影/a.strm'
    file.write_text(f'http://nas/redirect?path=/Media/a.mkv&pickcode=pick1&driveId=drive1&sig={sig}')
    key = tmp_path / 'key'
    key.write_bytes(KEY)
    data = tmp_path / 'data'
    (data / 'video-size-evidence').mkdir(parents=True)
    (data / 'video-size-relay-status').mkdir()
    monkeypatch.setattr(AppPaths, 'ROOT', data)
    monkeypatch.setattr(AppPaths, 'STRM_KEY', key)
    binding = {'agent_id': 'fixture-agent', 'drive_account_id': 'fixture-nas',
               'agent_token_sha256': hashlib.sha256(TOKEN.encode()).hexdigest()}
    (data / 'video-size-evidence/agent-binding.json').write_text(json.dumps(binding))
    identity = tmp_path / 'agent.json'
    identity.write_text(json.dumps({'agentId': 'fixture-agent', 'driveAccountId': 'fixture-nas', 'token': TOKEN}))
    CloudDriveRepo(conn).add({'id': 'drive1', 'name': 'fixture', 'kind': 'pan115', 'configs': {'cookie': 'private-cookie'}})
    center = JobCenter(conn, SimpleNamespace(config=SimpleNamespace(localMediaRoot=str(root), jobRetentionDays=30)), SimpleNamespace())
    root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)['id']
    scan_root(conn, root_id, signing_key=KEY)
    calls = []

    class Client:
        async def list(self, path, *, strict, **kwargs):
            calls.append((path, strict, kwargs.get('fresh')))
            return [SimpleNamespace(id='file1', path='/Media/a.mkv', pickcode='pick1', size=123456789, is_directory=False)]

    monkeypatch.setattr('app.job_center.video_size_maintenance.make_drive_client', lambda *args: Client())
    # Deployment adoption supplies an already verified G0 and a real directory
    # relay before the application is allowed to publish subsequent generations.
    observed = utcnow() - timedelta(days=24)
    times = {'observed_at': observed.isoformat(), 'expires_at': (observed + timedelta(days=30)).isoformat()}
    entry = {'ref': '电影/a.strm', 'strm_sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
             'cloud_identity_digest': hashlib.sha256(b'drive1\x00pick1').hexdigest(),
             'strm_size_bytes': file.stat().st_size, 'video_size_bytes': 123456789,
             'mtime': file.stat().st_mtime_ns // 1000000000}
    report = {'schema': 1, 'complete': True, 'scope': 'full', 'issues': [], 'root': str(root),
              'root_id': root_id, 'binding_version': 1, 'job_id': str(uuid.uuid4()),
              'account_context': {'drive1': credential_digest(CloudDriveRepo(conn).fetch_all()[0])},
              'entries': [entry], 'entry_times': {entry['ref']: times}, **times}
    relay = {'schema': 1, 'enabled': True, **binding,
             **{k: report[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
    store = SizePublicationStore(data / 'video-size-evidence/active.json')
    initial = store.prepare(report, relay)
    store.activate(initial, None, validate=lambda: None)
    (data / 'video-size-lifecycle-required.json').write_text('{"schema":1,"required":true}')
    source = PolicySource(data / 'video-size-evidence', data / 'video-size-relay-status', root, identity, key)
    with TestClient(create_app(source, transport=httpx.MockTransport(lambda _: httpx.Response(500)))) as client:
        assert client.get('/healthz').status_code == 200
    yield SimpleNamespace(center=center, conn=conn, root=root, root_id=root_id, file=file,
                          calls=calls, source=source, binding=binding)
    conn.close()


def execute(h, job_id):
    with h.conn:
        h.conn.execute('UPDATE job_run SET next_run_at=? WHERE id=?', (iso(utcnow() - timedelta(seconds=1)), job_id))
    job = h.center.store.acquire_for_lane('system')
    assert job['id'] == job_id
    asyncio.run(h.center._execute(job))
    if h.center.store.get(job_id)['state'] == 'running':
        h.center.store.finish(job_id, 'succeeded', 'fixture owner finished')


def acknowledge(h):
    with TestClient(create_app(h.source, transport=httpx.MockTransport(lambda _: httpx.Response(500)))) as client:
        assert client.get('/healthz').status_code == 200


def publish(h):
    result = h.center.video_size_maintenance.enqueue(h.root_id)
    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    acknowledge(h)
    execute(h, result['jobId'])
    return result['jobId']


def prepare_waiting(h, *, renew_all=True):
    result = h.center.video_size_maintenance.enqueue(
        h.root_id, renew_all=renew_all
    )
    active = evidence_path().read_bytes()
    with publication_read_lock(evidence_path()):
        with pytest.raises(_JobDeferred):
            execute(h, result['jobId'])
    row = h.center.video_size_maintenance.state.publication(job_id=result['jobId'])
    assert row['state'] == 'prepared'
    assert h.center.store.get(result['jobId'])['state'] == 'waiting_retry'
    assert evidence_path().read_bytes() == active
    return result['jobId'], row, active


def cancel_via_api(h, job_id):
    app = FastAPI()
    read_model = JobReadModel(h.conn, h.center.store, manual_pack_gaps=lambda identifier: h.center.pipeline.manual_pack_gaps(identifier))
    app.include_router(jobs_router(SimpleNamespace(job_read_model=read_model, job_commands=JobCommands(h.conn, read_model.tasks, h.center.store, read_model))))
    with TestClient(app) as client:
        return client.post(f'/api/v1/jobs/job:{job_id}/cancel')


def write_head_allowlist(h):
    credentials = {
        row['id']: credential_digest(row)
        for row in CloudDriveRepo(h.conn).fetch_all()
        if row['kind'] == 'pan115'
    }
    value = {
        'schema': 1,
        'root_id': h.root_id,
        'binding_version': 1,
        'account_context': credentials,
        'agent_binding_digest': maintenance_jobs.agent_binding()[1],
        'entries': [{
            'ref': '电影/a.strm',
            'strm_sha256': hashlib.sha256(h.file.read_bytes()).hexdigest(),
            'cloud_identity_digest': hashlib.sha256(b'drive1\x00pick1').hexdigest(),
        }],
    }
    path = maintenance_jobs.head_exception_path()
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path, value


def install_head_transport(monkeypatch, calls, *, video_size=222_333_444):
    original = maintenance_jobs.supplement_missing_sizes

    async def request(request: httpx.Request):
        calls.append((request.method, str(request.url), request.headers['user-agent']))
        if request.url.host == '127.0.0.1':
            assert request.url.port == 11580
            return httpx.Response(
                307,
                headers={'Location': 'https://cdn.example.test/file?token=private'},
            )
        assert request.url.host == 'cdn.example.test'
        return httpx.Response(
            200,
            headers={'Content-Length': str(video_size), 'Content-Encoding': 'identity'},
        )

    async def supplement(*args, **kwargs):
        return await original(
            *args, **kwargs, transport=httpx.MockTransport(request),
        )

    monkeypatch.setattr(
        maintenance_jobs, 'supplement_missing_sizes', supplement,
    )


class MissingDirectoryClient:
    def __init__(self, calls):
        self.calls = calls

    async def list(self, path, *, strict, **kwargs):
        self.calls.append((path, strict, kwargs.get('fresh')))
        return []


def test_scheduler_is_opt_in_database_only_and_deduplicates(setup, monkeypatch):
    h = setup
    handler = h.center.video_size_maintenance
    assert handler.enqueue_due() == 0
    handler.configure(h.root_id, True, True)
    monkeypatch.setattr('app.job_center.video_size_maintenance.agent_binding', lambda: pytest.fail('scheduler read file'))
    monkeypatch.setattr(h.center.video_sizes, 'context', lambda *args, **kw: pytest.fail('scheduler checked filesystem'))
    now = utcnow()
    assert handler.enqueue_due(now) == 1
    assert handler.enqueue_due(now + timedelta(minutes=1)) == 0
    assert handler.enqueue_due(now + timedelta(minutes=16)) == 1
    assert h.conn.execute("SELECT COUNT(*) FROM job_run WHERE kind='strm_video_size_maintain'").fetchone()[0] == 1
    assert not h.calls and evidence_path().exists()


def test_real_ack_required_and_restart_resumes_without_provider_recollection(setup):
    h = setup
    result = h.center.video_size_maintenance.enqueue(h.root_id)
    assert h.center.video_size_maintenance.enqueue(h.root_id)['jobId'] == result['jobId']
    before = h.file.read_bytes()
    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    row = h.center.video_size_maintenance.state.publication(job_id=result['jobId'])
    assert row['state'] == 'switched' and len(h.calls) == 1
    assert h.center.store.get(result['jobId'])['state'] == 'waiting_retry'
    assert 'private-cookie' not in h.center.store.get(result['jobId'])['metadata_json']
    # Simulate a restarted execution owner; immutable candidate drives recovery.
    h.center = JobCenter(h.conn, h.center.pipeline, SimpleNamespace())
    acknowledge(h)
    execute(h, result['jobId'])
    row = h.center.video_size_maintenance.state.publication(job_id=result['jobId'])
    assert row['state'] == 'confirmed' and len(h.calls) == 1
    assert all(call[2] is True for call in h.calls)
    assert h.file.read_bytes() == before
    assert load_size_publication(evidence_path(), 'relay').revision.generation == row['generation']


def test_unchanged_valid_tree_does_not_query_provider_or_publish_again(setup):
    h = setup
    publish(h)
    original = evidence_path().read_bytes()
    job = h.center.video_size_maintenance.enqueue(h.root_id)
    execute(h, job['jobId'])
    assert len(h.calls) == 1 and evidence_path().read_bytes() == original
    assert h.conn.execute('SELECT COUNT(*) FROM video_size_publication').fetchone()[0] == 1


def test_delivery_target_gets_fresh_evidence_and_ack_even_when_tree_is_unchanged(setup):
    h = setup
    publish(h)
    previous = load_size_publication(evidence_path(), 'evidence')
    result = h.center.video_size_maintenance.enqueue(h.root_id)
    with h.conn:
        row = h.conn.execute('SELECT metadata_json FROM job_run WHERE id=?', (result['jobId'],)).fetchone()
        metadata = json.loads(row[0])
        metadata.update(deliverySizeIntentIds=['delivered-intent'], selectedRefs=['电影/a.strm'])
        h.conn.execute('UPDATE job_run SET metadata_json=? WHERE id=?', (json.dumps(metadata),result['jobId']))
    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    acknowledge(h)
    execute(h, result['jobId'])
    row = h.center.video_size_maintenance.state.publication(job_id=result['jobId'])
    assert row['state'] == 'confirmed' and len(h.calls) == 2
    current = load_size_publication(evidence_path(), 'evidence')
    assert current.revision != previous.revision
    assert current.manifest['entry_times']['电影/a.strm']['observed_at'] > previous.manifest['entry_times']['电影/a.strm']['observed_at']


def test_read_only_draft_can_later_publish_without_recollecting(setup):
    h = setup
    handler = h.center.video_size_maintenance
    handler.configure(h.root_id, True, False)
    now = utcnow()
    handler.enqueue_due(now)
    job_id = h.conn.execute("SELECT id FROM job_run WHERE kind='strm_video_size_maintain'").fetchone()[0]
    execute(h, job_id)
    assert len(h.calls) == 1
    row = handler.state.publication(job_id=job_id)
    assert row['state'] == 'verified'
    assert load_size_publication(evidence_path(), 'evidence').revision.generation != row['generation']
    handler.configure(h.root_id, True, True)
    result = handler.enqueue(h.root_id)
    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    acknowledge(h)
    execute(h, result['jobId'])
    assert len(h.calls) == 1 and handler.state.publication(job_id=result['jobId'])['state'] == 'confirmed'


def test_failed_partial_collection_keeps_old_pointer_and_exact_failed_report(setup, monkeypatch):
    h = setup
    publish(h)
    original = evidence_path().read_bytes()

    class Missing:
        async def list(self, *args, **kwargs):
            return []

    monkeypatch.setattr('app.job_center.video_size_maintenance.make_drive_client', lambda *args: Missing())
    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    with pytest.raises(VideoSizeMaintenanceError):
        execute(h, result['jobId'])
    assert evidence_path().read_bytes() == original
    report = json.loads((evidence_path().parent / (result['jobId'] + '.json')).read_text())
    assert not report['scope_complete'] and not report['complete'] and report['issues']
    assert h.center.video_size_maintenance.state.publication(job_id=result['jobId']) is None


def test_directory_missing_uses_frozen_head_exception_and_publishes_same_generation(
    setup, monkeypatch,
):
    h = setup
    allowlist_path, _allowlist = write_head_allowlist(h)
    directory_calls = []
    head_calls = []
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: MissingDirectoryClient(directory_calls),
    )
    install_head_transport(monkeypatch, head_calls)

    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    job_id = result['jobId']
    frozen = json.loads(h.center.store.get(job_id)['metadata_json'])
    assert frozen['headExceptionsSha256'] == hashlib.sha256(
        allowlist_path.read_bytes()
    ).hexdigest()
    assert str(uuid.UUID(frozen['headSupplementId'])) == frozen['headSupplementId']

    with pytest.raises(_JobDeferred):
        execute(h, job_id)

    raw_path = report_path(job_id)
    raw_bytes = raw_path.read_bytes()
    raw = json.loads(raw_bytes)
    assert raw['scope'] == 'selected'
    assert raw['scope_complete'] is False and raw['complete'] is False
    assert raw['entries'] == []
    assert raw['issues'] == [{'ref': '电影/a.strm', 'reason': 'source_file_missing'}]

    supplemental_path = report_path(frozen['headSupplementId'])
    supplemental = json.loads(supplemental_path.read_text())
    assert supplemental['kind'] == 'video-size-head-supplement'
    assert supplemental['parent_job_id'] == job_id
    assert supplemental['allowlist_sha256'] == frozen['headExceptionsSha256']
    assert supplemental['entries'][0]['video_size_bytes'] == 222_333_444
    assert supplemental['audits'][0]['reason'] == 'head_verified'
    serialized = supplemental_path.read_text()
    assert 'pick1' not in serialized
    assert '/Media/' not in serialized
    assert 'token=private' not in serialized
    assert 'sig=' not in serialized

    publication = h.center.video_size_maintenance.state.publication(job_id=job_id)
    assert publication['state'] == 'switched'
    evidence = load_size_publication(evidence_path(), 'evidence')
    relay = load_size_publication(evidence_path(), 'relay')
    assert evidence.revision == relay.revision
    assert evidence.revision.generation == publication['generation']
    assert evidence.manifest['entries'][0]['video_size_bytes'] == 222_333_444
    provenance = evidence.manifest['head_supplement']
    assert provenance['report_id'] == frozen['headSupplementId']
    assert provenance['allowlist_sha256'] == frozen['headExceptionsSha256']
    assert provenance['audits'] == supplemental['audits']
    assert len(directory_calls) == 1
    assert [call[0] for call in head_calls] == ['HEAD', 'HEAD']

    acknowledge(h)
    execute(h, job_id)
    assert h.center.video_size_maintenance.state.publication(job_id=job_id)['state'] == 'confirmed'
    assert raw_path.read_bytes() == raw_bytes
    assert len(directory_calls) == 1
    assert len(head_calls) == 2


def test_missing_without_allowlist_never_calls_head_and_keeps_partial(setup, monkeypatch):
    h = setup
    directory_calls = []
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: MissingDirectoryClient(directory_calls),
    )
    monkeypatch.setattr(
        maintenance_jobs,
        'supplement_missing_sizes',
        lambda *_args, **_kwargs: pytest.fail('HEAD exception must stay disabled'),
    )

    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    frozen = json.loads(h.center.store.get(result['jobId'])['metadata_json'])
    assert frozen['headExceptionsSha256'] is None
    assert frozen['headSupplementId'] is None
    with pytest.raises(VideoSizeMaintenanceError, match='maintenance_report_invalid'):
        execute(h, result['jobId'])

    raw = json.loads(report_path(result['jobId']).read_text())
    assert raw['scope_complete'] is False
    assert raw['issues'] == [{'ref': '电影/a.strm', 'reason': 'source_file_missing'}]
    assert len(directory_calls) == 1


def test_allowlist_rotation_after_enqueue_blocks_before_directory_or_head(
    setup, monkeypatch,
):
    h = setup
    allowlist_path, _allowlist = write_head_allowlist(h)
    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    allowlist_path.write_bytes(allowlist_path.read_bytes() + b'\n')
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: pytest.fail('directory listing must not start'),
    )
    monkeypatch.setattr(
        maintenance_jobs,
        'supplement_missing_sizes',
        lambda *_args, **_kwargs: pytest.fail('HEAD must not start'),
    )

    with pytest.raises(VideoSizeMaintenanceError, match='size_account_or_binding_changed'):
        execute(h, result['jobId'])

    assert not report_path(result['jobId']).exists()
    assert h.center.video_size_maintenance.state.publication(job_id=result['jobId']) is None


def test_ack_recovery_reuses_candidate_without_head_or_provider_read(setup, monkeypatch):
    h = setup
    write_head_allowlist(h)
    directory_calls = []
    head_calls = []
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: MissingDirectoryClient(directory_calls),
    )
    install_head_transport(monkeypatch, head_calls, video_size=333_444_555)
    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)

    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    assert len(directory_calls) == 1 and len(head_calls) == 2

    h.center = JobCenter(h.conn, h.center.pipeline, SimpleNamespace())
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: pytest.fail('ACK recovery must not read provider'),
    )

    async def no_head(*_args, **_kwargs):
        pytest.fail('ACK recovery must not repeat HEAD')

    monkeypatch.setattr(maintenance_jobs, 'supplement_missing_sizes', no_head)
    acknowledge(h)
    execute(h, result['jobId'])

    publication = h.center.video_size_maintenance.state.publication(job_id=result['jobId'])
    assert publication['state'] == 'confirmed'
    assert len(directory_calls) == 1 and len(head_calls) == 2
    assert load_size_publication(
        evidence_path(), 'evidence'
    ).revision.generation == publication['generation']


def test_prepare_recovery_reuses_fresh_immutable_head_supplement(setup, monkeypatch):
    h = setup
    write_head_allowlist(h)
    directory_calls = []
    head_calls = []
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: MissingDirectoryClient(directory_calls),
    )
    install_head_transport(monkeypatch, head_calls, video_size=444_555_666)
    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    with h.conn:
        h.conn.execute(
            'UPDATE job_run SET next_run_at=? WHERE id=?',
            (iso(utcnow() - timedelta(seconds=1)), result['jobId']),
        )
    job = h.center.store.acquire_for_lane('system')
    frozen = h.center.video_size_maintenance._freeze(job)
    original_prepare = SizePublicationStore.prepare
    attempts = 0

    def fail_once(store, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SizePublicationError('fixture_prepare_interrupted')
        return original_prepare(store, *args, **kwargs)

    monkeypatch.setattr(SizePublicationStore, 'prepare', fail_once)
    with pytest.raises(SizePublicationError, match='fixture_prepare_interrupted'):
        asyncio.run(h.center.video_size_maintenance._prepare(job, frozen))

    supplement_id = frozen['headSupplementId']
    assert report_path(result['jobId']).exists()
    assert report_path(supplement_id).exists()
    assert len(directory_calls) == 1 and len(head_calls) == 2

    async def no_head(*_args, **_kwargs):
        pytest.fail('fresh immutable supplement must be reused')

    monkeypatch.setattr(maintenance_jobs, 'supplement_missing_sizes', no_head)
    monkeypatch.setattr(
        maintenance_jobs,
        'make_drive_client',
        lambda *_args: pytest.fail('immutable raw report must be reused'),
    )
    row = asyncio.run(h.center.video_size_maintenance._prepare(job, frozen))

    assert row['state'] == 'prepared'
    assert attempts == 2
    assert len(directory_calls) == 1 and len(head_calls) == 2
    candidate = maintenance_jobs.candidate_report(
        h.center.video_size_maintenance.state.revision(row)
    )
    assert candidate['entries'][0]['video_size_bytes'] == 444_555_666


def test_relay_shared_lock_defers_publication_and_retry_uses_existing_candidate(setup):
    h = setup
    publish(h)
    original = evidence_path().read_bytes()
    result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
    with publication_read_lock(evidence_path()):
        with pytest.raises(_JobDeferred):
            execute(h, result['jobId'])
        assert evidence_path().read_bytes() == original
    assert len(h.calls) == 2
    with pytest.raises(_JobDeferred):
        execute(h, result['jobId'])
    acknowledge(h)
    execute(h, result['jobId'])
    assert len(h.calls) == 2


def test_context_rotation_and_cancel_stop_before_provider_or_publication(setup):
    h = setup
    result = h.center.video_size_maintenance.enqueue(h.root_id)
    with h.conn:
        h.conn.execute("UPDATE cloud_drive_config SET value='changed'")
    with pytest.raises(VideoSizeMaintenanceError, match='size_account_or_binding_changed'):
        execute(h, result['jobId'])
    assert not h.calls and h.center.video_size_maintenance.state.publication(job_id=result['jobId']) is None


def test_cancel_before_prepared_stops_without_publication(setup, monkeypatch):
    h = setup
    real_checkpoint = h.center._checkpoint

    def checkpoint(job_id):
        if h.calls:
            h.center.store.request_cancel(job_id)
        real_checkpoint(job_id)

    monkeypatch.setattr(h.center, '_checkpoint', checkpoint)
    result = h.center.video_size_maintenance.enqueue(h.root_id)
    with pytest.raises(_CancelledAtCheckpoint):
        execute(h, result['jobId'])
    assert h.center.video_size_maintenance.state.publication(job_id=result['jobId']) is None
    assert h.center.store.get(result['jobId'])['state'] == 'cancelled'


def test_state_requires_outer_transaction_and_migration_rolls_back_without_old_changes(setup):
    h = setup
    with pytest.raises(RuntimeError, match='size_state_transaction_required'):
        VideoSizeState(h.conn).configure(h.root_id, True, True)
    with catalog_transaction(h.conn):
        VideoSizeState(h.conn).configure(h.root_id, True, True)
    assert h.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not h.conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('capability_state', ['missing', 'static'])
def test_stale_relay_capability_blocks_prepared_candidate_before_cas(
    setup, capability_state,
):
    h = setup
    job_id, prepared, active = prepare_waiting(h)
    capability = evidence_path().parent.parent / 'video-size-relay-status/capability.json'
    if capability_state == 'missing':
        capability.unlink()
    else:
        value = json.loads(capability.read_text())
        value['mode'] = 'static'
        capability.write_text(json.dumps(value))

    with pytest.raises(VideoSizeMaintenanceError, match='size_relay_migration_required'):
        execute(h, job_id)

    assert evidence_path().read_bytes() == active
    failed = h.center.video_size_maintenance.state.publication(job_id=job_id)
    assert failed['generation'] == prepared['generation']
    assert failed['state'] == 'failed'
    assert failed['last_error'] == 'size_relay_migration_required'


def test_ack_timeout_starts_when_old_prepared_candidate_is_switched(setup):
    h = setup
    job_id, prepared, _active = prepare_waiting(h)
    old = iso(utcnow() - timedelta(days=2))
    with h.conn:
        h.conn.execute(
            'UPDATE video_size_publication SET created_at=? WHERE generation=?',
            (old, prepared['generation']),
        )

    with pytest.raises(_JobDeferred):
        execute(h, job_id)

    switched = h.center.video_size_maintenance.state.publication(job_id=job_id)
    assert switched['state'] == 'switched'
    assert switched['created_at'] == old
    assert switched['switched_at'] is not None
    assert datetime.fromisoformat(switched['switched_at']) > utcnow() - timedelta(minutes=1)
    assert not h.center.video_size_maintenance.state.acknowledgements_expired(switched)
    assert h.center.store.get(job_id)['state'] == 'waiting_retry'


@pytest.mark.parametrize('publication_state', ['prepared', 'switched'])
def test_waiting_publication_cannot_be_cancelled_or_orphaned(setup, publication_state):
    h = setup
    if publication_state == 'prepared':
        job_id, row, _active = prepare_waiting(h)
    else:
        result = h.center.video_size_maintenance.enqueue(h.root_id, renew_all=True)
        job_id = result['jobId']
        with pytest.raises(_JobDeferred):
            execute(h, job_id)
        row = h.center.video_size_maintenance.state.publication(job_id=job_id)
        assert row['state'] == 'switched'

    response = cancel_via_api(h, job_id)

    assert response.status_code == 409
    assert h.center.store.get(job_id)['state'] == 'waiting_retry'
    retained = h.center.video_size_maintenance.state.publication(job_id=job_id)
    assert retained['state'] == publication_state
    assert retained['generation'] == row['generation']
    assert (
        evidence_path().parent / 'generations' / f"{row['generation']}.json"
    ).is_file()
    assert h.conn.execute(
        'SELECT COUNT(*) FROM video_size_publication WHERE job_id=?', (job_id,)
    ).fetchone()[0] == 1


def test_switched_automatic_publication_confirms_after_auto_publish_is_disabled(setup):
    h = setup
    handler = h.center.video_size_maintenance
    handler.configure(h.root_id, True, True)
    assert handler.enqueue_due(utcnow()) == 1
    job_id = h.conn.execute(
        "SELECT id FROM job_run WHERE kind='strm_video_size_maintain'"
    ).fetchone()[0]
    with pytest.raises(_JobDeferred):
        execute(h, job_id)
    assert handler.state.publication(job_id=job_id)['state'] == 'switched'

    handler.configure(h.root_id, True, False)
    acknowledge(h)
    execute(h, job_id)

    assert handler.state.publication(job_id=job_id)['state'] == 'confirmed'
    assert len(h.calls) == 1


@pytest.mark.parametrize(
    ('field', 'replacement'),
    [
        ('agent_id', 'rotated-agent'),
        ('drive_account_id', 'rotated-drive-account'),
        ('agent_token_sha256', 'f' * 64),
    ],
)
def test_each_agent_binding_field_rotation_blocks_zero_read_reuse(
    setup, field, replacement,
):
    h = setup
    binding_path = evidence_path().parent / 'agent-binding.json'
    binding = json.loads(binding_path.read_text())
    assert binding[field] != replacement
    binding[field] = replacement
    binding_path.write_text(json.dumps(binding))

    with pytest.raises(
        VideoSizeMaintenanceError, match='size_agent_rebind_requires_review'
    ):
        h.center.video_size_maintenance.enqueue(h.root_id)

    assert not h.calls
    assert h.conn.execute(
        "SELECT COUNT(*) FROM job_run WHERE kind='strm_video_size_maintain'"
    ).fetchone()[0] == 0


def test_required_lifecycle_rejects_a_missing_active_pointer(setup):
    evidence_path().unlink()

    with pytest.raises(
        VideoSizeMaintenanceError, match='size_active_publication_missing'
    ):
        active_report()


def test_required_lifecycle_rejects_legacy_active_downgrade(setup):
    legacy = load_size_publication(evidence_path(), 'evidence').manifest
    evidence_path().write_text(json.dumps(legacy))

    with pytest.raises(
        VideoSizeMaintenanceError, match='size_active_generation_required'
    ):
        active_report()


def test_weaker_manual_and_scheduled_modes_reuse_existing_pending_owner(setup):
    h = setup
    handler = h.center.video_size_maintenance
    job_id, pending, _active = prepare_waiting(h, renew_all=False)
    handler.configure(h.root_id, True, False)

    manual = handler.enqueue(h.root_id)
    scheduled = handler.enqueue(h.root_id, source='scheduled')

    assert manual['jobId'] == scheduled['jobId'] == job_id
    assert manual['deduplicated'] is scheduled['deduplicated'] is True
    owner = h.center.store.get(job_id)
    assert owner['mode'] == 'manual_maintain'
    assert pending['state'] == 'prepared'
    assert h.conn.execute(
        "SELECT COUNT(*) FROM job_run WHERE kind='strm_video_size_maintain'"
    ).fetchone()[0] == 1


def test_stronger_renew_all_intent_waits_for_weaker_pending_owner(setup):
    h = setup
    handler = h.center.video_size_maintenance
    owner_id, owner_publication, _active = prepare_waiting(h, renew_all=False)

    stronger = handler.enqueue(h.root_id, renew_all=True)

    assert stronger['jobId'] != owner_id
    stronger_job = h.center.store.get(stronger['jobId'])
    assert stronger_job['mode'] == 'manual_renew_all'
    assert json.loads(stronger_job['metadata_json'])['renewAll'] is True
    with pytest.raises(_JobDeferred):
        execute(h, stronger['jobId'])

    assert h.center.store.get(stronger['jobId'])['state'] == 'waiting_retry'
    assert h.center.store.get(owner_id)['state'] == 'waiting_retry'
    assert handler.state.publication(job_id=owner_id) == owner_publication
    assert handler.state.publication(job_id=stronger['jobId']) is None
    assert len(h.calls) == 1


@pytest.mark.parametrize('owner_state', ['terminal', 'missing'])
def test_lost_pending_owner_preserves_active_and_recovers_without_provider_read(
    setup, owner_state,
):
    h = setup
    handler = h.center.video_size_maintenance
    owner_result = handler.enqueue(h.root_id, renew_all=True)
    owner_id = owner_result['jobId']
    with pytest.raises(_JobDeferred):
        execute(h, owner_id)
    owner_publication = handler.state.publication(job_id=owner_id)
    assert owner_publication['state'] == 'switched'
    acknowledge(h)
    active = evidence_path().read_bytes()

    if owner_state == 'terminal':
        h.center.store.finish(owner_id, 'failed', 'fixture owner lost')
    else:
        with h.conn:
            h.conn.execute('DELETE FROM job_run WHERE id=?', (owner_id,))

    recovery = handler.enqueue(h.root_id)
    assert recovery['jobId'] != owner_id
    with publication_read_lock(evidence_path()):
        with pytest.raises(_JobDeferred):
            execute(h, recovery['jobId'])

    assert evidence_path().read_bytes() == active
    released = handler.state.publication(generation=owner_publication['generation'])
    assert released['state'] == 'failed'
    assert released['last_error'] == 'size_publication_owner_lost'
    replacement = handler.state.publication(job_id=recovery['jobId'])
    assert replacement['state'] == 'prepared'
    assert replacement['generation'] != owner_publication['generation']
    assert len(h.calls) == 1

    with pytest.raises(_JobDeferred):
        execute(h, recovery['jobId'])
    acknowledge(h)
    execute(h, recovery['jobId'])

    assert handler.state.publication(job_id=recovery['jobId'])['state'] == 'confirmed'
    assert len(h.calls) == 1


def test_v77_migration_is_additive_and_failure_rolls_back_old_data(tmp_path):
    from app.migrations.v77_video_size_maintenance import VERSION, apply

    def legacy(path):
        connection = sqlite3.connect(path)
        connection.execute(
            'CREATE TABLE schema_migration '
            '(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)'
        )
        connection.execute('CREATE TABLE asset_root (id TEXT PRIMARY KEY)')
        connection.execute('CREATE TABLE legacy_business (id INTEGER PRIMARY KEY, value TEXT)')
        connection.execute("INSERT INTO asset_root VALUES ('root-old')")
        connection.execute("INSERT INTO legacy_business VALUES (1, 'preserved')")
        connection.commit()
        return connection

    migrated = legacy(tmp_path / 'v76.sqlite')
    before = {
        row[0]: row[1]
        for row in migrated.execute(
            "SELECT name,sql FROM sqlite_master "
            "WHERE type IN ('table','index') AND sql IS NOT NULL"
        )
    }
    with migrated:
        apply(migrated)
    after = {
        row[0]: row[1]
        for row in migrated.execute(
            "SELECT name,sql FROM sqlite_master "
            "WHERE type IN ('table','index') AND sql IS NOT NULL"
        )
    }
    assert {name: after[name] for name in before} == before
    assert set(after) - set(before) == {
        'video_size_schedule',
        'video_size_publication',
        'video_size_pending_publication',
        'video_size_publication_history',
    }
    assert migrated.execute('SELECT * FROM legacy_business').fetchall() == [
        (1, 'preserved')
    ]
    assert migrated.execute(
        'SELECT COUNT(*) FROM schema_migration WHERE version=?', (VERSION,)
    ).fetchone()[0] == 1
    assert not migrated.execute('PRAGMA foreign_key_check').fetchall()
    migrated.close()

    failed = legacy(tmp_path / 'v76-failed.sqlite')
    failed.execute(
        'CREATE TABLE video_size_publication '
        '(generation TEXT PRIMARY KEY, legacy_value TEXT)'
    )
    failed.execute(
        "INSERT INTO video_size_publication VALUES ('old-generation', 'untouched')"
    )
    failed.commit()
    failed.execute('BEGIN')
    with pytest.raises(sqlite3.OperationalError):
        apply(failed)
    failed.rollback()

    assert failed.execute('SELECT * FROM legacy_business').fetchall() == [
        (1, 'preserved')
    ]
    assert failed.execute('SELECT * FROM video_size_publication').fetchall() == [
        ('old-generation', 'untouched')
    ]
    assert failed.execute(
        "SELECT name FROM sqlite_master WHERE name='video_size_schedule'"
    ).fetchone() is None
    assert failed.execute(
        'SELECT COUNT(*) FROM schema_migration WHERE version=?', (VERSION,)
    ).fetchone()[0] == 0
    failed.close()


def retry_via_api(h, job_id):
    app = FastAPI()
    read = JobReadModel(h.conn, h.center.store, manual_pack_gaps=lambda identifier: h.center.pipeline.manual_pack_gaps(identifier))
    app.include_router(jobs_router(SimpleNamespace(job_read_model=read, job_commands=JobCommands(h.conn, read.tasks, h.center.store, read, retry_video_size=h.center.retry_video_size))))
    with TestClient(app) as client:
        return client.post(f'/api/v1/jobs/job:{job_id}/retry')


def test_failed_publication_retry_gets_new_journal_and_keeps_old_evidence(setup):
    h = setup
    old_id, publication, active = prepare_waiting(h)
    old_report = report_path(old_id).read_bytes()
    with catalog_transaction(h.conn):
        h.center.video_size_maintenance.state.mark(publication['generation'], 'failed', error='maintenance_current_changed')
    h.center.store.finish(old_id, 'failed', 'size_publication_requires_review', failure_code='size_publication_requires_review')
    response = retry_via_api(h, old_id)
    assert response.status_code == 200
    new_id = response.json()['id'].removeprefix('job:')
    assert response.json()['jobId'] == new_id
    assert new_id != old_id
    assert json.loads(h.center.store.get(new_id)['metadata_json'])['renewAll'] is True
    assert retry_via_api(h, old_id).json()['id'] == 'job:' + new_id
    assert evidence_path().read_bytes() == active
    with pytest.raises(_JobDeferred):
        execute(h, new_id)
    acknowledge(h)
    execute(h, new_id)
    assert h.center.store.get(new_id)['state'] == 'succeeded'
    assert h.center.store.get(old_id)['state'] == 'failed'
    assert h.center.video_size_maintenance.state.publication(job_id=old_id)['state'] == 'failed'
    assert h.center.video_size_maintenance.state.publication(job_id=new_id)['state'] == 'confirmed'
    assert report_path(old_id).read_bytes() == old_report


def test_failed_readonly_collection_retry_never_overwrites_immutable_report(setup, monkeypatch):
    h = setup

    class Missing:
        async def list(self, *args, **kwargs):
            return []

    class Present:
        async def list(self, *args, **kwargs):
            return [SimpleNamespace(id='file1', path='/Media/a.mkv', pickcode='pick1', size=123456789, is_directory=False)]

    monkeypatch.setattr('app.job_center.video_size_jobs.make_drive_client', lambda *_: Missing())
    result = h.center.video_sizes.enqueue(h.root_id, selected_refs=['电影/a.strm'])
    old_id = result['jobId']
    with pytest.raises(_JobDeferred):
        execute(h, old_id)
    old_report = report_path(old_id).read_bytes()
    active = evidence_path().read_bytes()
    monkeypatch.setattr('app.job_center.video_size_jobs.make_drive_client', lambda *_: Present())
    response = retry_via_api(h, old_id)
    assert response.status_code == 200
    new_id = response.json()['id'].removeprefix('job:')
    assert old_id != new_id
    assert json.loads(h.center.store.get(new_id)['metadata_json'])['selectedRefs'] == ['电影/a.strm']
    assert retry_via_api(h, old_id).json()['id'] == 'job:' + new_id
    execute(h, new_id)
    assert h.center.store.get(new_id)['state'] == 'succeeded'
    assert h.center.store.get(old_id)['state'] == 'failed'
    assert report_path(old_id).read_bytes() == old_report
    assert json.loads(report_path(new_id).read_text())['scope_complete'] is True
    assert evidence_path().read_bytes() == active  # read-only stays read-only


def test_size_retry_checks_current_root_before_enqueue_and_rejects_running_job(setup):
    h = setup
    result = h.center.video_sizes.enqueue(h.root_id)
    assert retry_via_api(h, result['jobId']).status_code == 409
    h.center.store.finish(result['jobId'], 'failed', 'old failure')
    count = h.conn.execute('SELECT count(*) FROM job_run').fetchone()[0]
    h.root.rename(h.root.with_name('unavailable-media'))
    assert retry_via_api(h, result['jobId']).status_code == 409
    assert h.conn.execute('SELECT count(*) FROM job_run').fetchone()[0] == count

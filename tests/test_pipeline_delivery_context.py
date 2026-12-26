"""Frozen production pipeline integration with fake provider calls."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.asset_delivery import AssetDelivery
from app.application.delivery_reservation import DeliveryReservationService
from app.application.asset_inventory import register_root
from app.application.pipeline_delivery_context import DeliveryContextError, prepare_delivery_config
from app.application.organizer_evidence import final_result
from app.config import AppConfig, AppPaths
from app.contracts.delivery_reservation import ReservationRequest
from app.services.notify import format_ingest_batch
from app.services.pan115 import CloudFile
from current_pipeline import engine_for, movie_subscription


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path, configured=False)
    media = Path(engine.config.localMediaRoot)
    media.mkdir()
    root = register_root(conn, media, initialize_marker=True, mount_confirmed=True)
    with conn:
        conn.execute("UPDATE asset_root SET health='healthy',reason='complete' WHERE id=?", (root['id'],))
    key = tmp_path / 'strm-sign.key'
    key.write_bytes(b'delivery-key-32-bytes-for-testing!!')
    monkeypatch.setattr(AppPaths, 'STRM_KEY', key)
    engine.drive_repo.add({'id':'drive-a', 'name':'115', 'kind':'pan115', 'configs':{'cookie':'test-private-cookie'}})
    engine.config.assetDelivery = {'enabled':True, 'rootId':root['id'], 'driveId':'drive-a', 'scope':'all'}
    engine.config.inventory = {"source":"filesystem", "rootId":root["id"], "bindingVersion":root["binding_version"]}
    subscription = movie_subscription()
    subscription['release_date'] = '2026-01-01'
    engine.subscription_repo.add(subscription)
    yield conn, engine, root, subscription
    conn.close()


def ready_task(delivery):
    conn, engine, root, subscription = delivery
    task, created = engine.store.create_task(subscription)
    assert created
    context = engine._asset_delivery_context(task)
    transfer = engine.store.find_or_create_transfer(task['id'], 'https://115.com/s/fake', 'drive-a', context.transfer_target_dir)
    engine.store.update_transfer(transfer['id'], state='completed', receive_phase='completed', discovered_files_json='[{"id":"file-a"}]')
    task = engine.store.set_fields(
        task['id'], state='pending_strm', cloud_file_id='file-a',
        transferred_cloud_file_id='file-a',
        cloud_path='/Media/电影/Test/Movie.mkv', pickcode='pickcode-a',
    )
    engine._request_emby = AsyncMock(side_effect=AssertionError('new task must not call Emby'))
    engine._confirm_emby = AsyncMock(side_effect=AssertionError('new task must not call Emby'))
    return task


@pytest.mark.parametrize('previous_scan_version', [False, True])
def test_scan_after_delivery_preserves_receipt_version_and_followups(delivery, previous_scan_version):
    from app.application.asset_inventory import scan_root
    from app.services.library_inventory import FilesystemLibrary

    conn, engine, root, _ = delivery
    asyncio.run(engine._generate_strm(ready_task(delivery)))
    receipt = dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone())
    local = Path(engine.config.localMediaRoot) / receipt['path']
    (local.parent / 'movie.nfo').write_text('<movie><tmdbid>901</tmdbid><title>Scanned metadata</title></movie>')
    if previous_scan_version:
        # Reproduce the production state left by the old scanner: the bytes
        # and identity match, but provenance alone created another version.
        original = conn.execute('SELECT * FROM asset_version WHERE id=?', (receipt['asset_version_id'],)).fetchone()
        observation = json.loads(original['observation_json'])
        observation['identity_source'] = 'nfo'
        with conn:
            conn.execute('INSERT INTO asset_version VALUES (?,?,?,?,?,?)',
                ('pre-fix-scan-version', receipt['asset_id'], 'pre-fix', json.dumps(observation), original['scan_id'], original['created_at']))
            conn.execute('UPDATE media_asset SET current_version_id=? WHERE id=?', ('pre-fix-scan-version', receipt['asset_id']))
    assert scan_root(conn, root['id'], signing_key=AppPaths.STRM_KEY.read_bytes())['status'] == 'published'
    assert conn.execute('SELECT current_version_id FROM media_asset WHERE id=?', (receipt['asset_id'],)).fetchone()[0] == receipt['asset_version_id']
    assert dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone()) == receipt
    assert conn.execute('SELECT count(*) FROM video_size_collection_intent').fetchone()[0] == 0
    library = FilesystemLibrary(conn, root['id'], root['binding_version'], engine.config.localMediaRoot)
    assert library.media_by_tmdb(901, 'movie')['title'] == 'Scanned metadata'


@pytest.mark.parametrize('change', ['identity', 'content'])
def test_scan_creates_a_new_asset_version_for_real_changes(delivery, change):
    from app.application.asset_inventory import scan_root

    conn, engine, root, _ = delivery
    asyncio.run(engine._generate_strm(ready_task(delivery)))
    receipt = dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone())
    local = Path(engine.config.localMediaRoot) / receipt['path']
    (local.parent / 'movie.nfo').write_text(f'<movie><tmdbid>{902 if change == "identity" else 901}</tmdbid></movie>')
    if change == 'content':
        local.write_text(local.read_text() + 'changed')
    scan_root(conn, root['id'], signing_key=AppPaths.STRM_KEY.read_bytes())
    assert conn.execute('SELECT current_version_id FROM media_asset WHERE id=?', (receipt['asset_id'],)).fetchone()[0] != receipt['asset_version_id']
    assert dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone()) == receipt




def test_frozen_context_contains_no_credentials_and_survives_pilot_disabled(delivery):
    _conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    assert task['completion_policy'] == 'asset_delivery_v1'
    assert 'test-private-cookie' not in task['delivery_context_json']
    context = engine._asset_delivery_context(task)
    assert context.transfer_target_dir == '/incoming/测试电影 (2026) {tmdb-901}'
    engine.config.assetDelivery = {'enabled':False}
    assert engine._asset_delivery_context(task) == context


def test_frozen_delivery_context_tolerates_reboot_device_drift_for_new_and_legacy_tasks(delivery):
    from app.application.pipeline_delivery_context import _legacy_binding

    conn, engine, root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    # Simulate NAS reboot where persisted asset_root.device differs from live st_dev.
    with conn:
        conn.execute('UPDATE asset_root SET device=device+1 WHERE id=?', (root['id'],))
    shifted_root = dict(conn.execute('SELECT * FROM asset_root WHERE id=?', (root['id'],)).fetchone())
    # New task context (hashed without device) remains valid.
    assert engine._asset_delivery_context(task).root_id == root['id']

    # Legacy task frozen before the fix (hashed with persisted asset_root.device)
    # also validates against the live mount without mutating historical records.
    legacy_payload = json.loads(task['delivery_context_json'])
    legacy_payload['root_binding_sha256'] = _legacy_binding(shifted_root)
    legacy_task = engine.store.set_fields(task['id'], delivery_context_json=json.dumps(legacy_payload))
    assert engine._asset_delivery_context(legacy_task).root_binding_sha256 == legacy_payload['root_binding_sha256']

    # Real mount identity changes (inode or binding_version) still fail closed.
    with conn:
        conn.execute('UPDATE asset_root SET inode=inode+1 WHERE id=?', (root['id'],))
    with pytest.raises(DeliveryContextError, match='delivery_root_binding_invalid'):
        engine._asset_delivery_context(legacy_task)
    with conn:
        conn.execute('UPDATE asset_root SET inode=?, binding_version=binding_version+1 WHERE id=?',
                     (root['inode'], root['id']))
    with pytest.raises(DeliveryContextError, match='delivery_binding_changed'):
        engine._asset_delivery_context(legacy_task)


@pytest.mark.parametrize('mutation,reason', [
    ('path','delivery_configuration_changed'), ('account','delivery_account_changed'),
    ('key','delivery_key_changed'), ('binding','delivery_binding_changed'),
])
def test_context_changes_fail_before_any_media_write(delivery, mutation, reason):
    conn, engine, root, _subscription = delivery
    task = ready_task(delivery)
    if mutation == 'path':
        engine.config.targetDir = '/Other'
    elif mutation == 'account':
        engine.drive_repo.add({'id':'drive-a','name':'115','kind':'pan115','configs':{'cookie':'rotated'}})
    elif mutation == 'key':
        AppPaths.STRM_KEY.write_bytes(b'x' * 32)
    else:
        with conn:
            conn.execute('UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?', (root['id'],))
    with pytest.raises(DeliveryContextError, match=reason):
        asyncio.run(engine.process(task))
    assert not list(Path(engine.config.localMediaRoot).rglob('*.strm'))
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 0


def test_missing_key_is_not_created_and_symlink_key_is_rejected(delivery, tmp_path):
    _conn, engine, _root, subscription = delivery
    AppPaths.STRM_KEY.unlink()
    with pytest.raises(DeliveryContextError, match='delivery_key_unavailable'):
        engine.store.create_task(subscription)
    assert not AppPaths.STRM_KEY.exists()
    another = tmp_path / 'real-key'
    another.write_bytes(b'x' * 32)
    AppPaths.STRM_KEY.symlink_to(another)
    with pytest.raises(DeliveryContextError, match='delivery_key_unavailable'):
        engine.store.create_task(subscription)


def test_pipeline_completes_after_strm_verification_and_preserves_audit_on_clear(delivery):
    conn, engine, _root, subscription = delivery
    task = ready_task(delivery)
    asyncio.run(engine.process(task))
    completed = engine.store.get_task(task['id'])
    assert completed['state'] == 'completed' and completed['asset_delivery_status'] == 'delivered'
    assert completed['stateLabel'] == '已交付'
    assert Path(completed['local_strm_path']).is_file()
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM presentation_observation').fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM video_size_collection_intent WHERE state='pending'").fetchone()[0] == 0
    assert '资产已交付' in format_ingest_batch([completed])
    assert 'Emby' not in format_ingest_batch([completed])
    events = conn.execute('SELECT COUNT(*) FROM pipeline_event WHERE task_id=?', (task['id'],)).fetchone()[0]
    cleared = engine.store.clear_subscription_history(subscription['id'])
    assert cleared['tasks'] == 0 and cleared['retainedTasks'] == 1 and cleared['taskIds'] == []
    assert cleared['events'] == 0 and cleared['candidates'] == 0
    assert not engine.store.list_tasks(subscription_id=subscription['id'])
    assert engine.store.get_task(task['id'])['delivery_receipt_id'] == completed['delivery_receipt_id']
    assert conn.execute('SELECT COUNT(*) FROM pipeline_event WHERE task_id=?', (task['id'],)).fetchone()[0] == events
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_unapproved_organizer_proof_cannot_repoint_delivery(delivery):
    conn, engine, _root, _subscription = delivery
    engine.config.organizeDedupeRule = 'size'
    task = ready_task(delivery)
    task = engine.store.set_fields(
        task['id'], state='pending_organize', cloud_path='/incoming/raw.mkv',
        transferred_cloud_file_id=None,
    )
    target_folder = '/Media/电影/测试电影 (2026) {tmdb-901}'
    target_path = f'{target_folder}/测试电影.2026.mkv'
    decision = {
        'rule': 'size', 'axis': '体积',
        'kept': {'name': '测试电影.2026.mkv', 'size': 200, 'origin': 'library'},
        'removed': [{'name': 'raw.mkv', 'size': 100, 'origin': 'incoming'}],
    }
    async def organize(*_args, **kwargs):
        intent = kwargs['prepare_intent']({
            'schema': 1,
            'source': {
                'id': 'file-a', 'name': 'raw.mkv', 'path': '/incoming/raw.mkv',
                'size': 100, 'pickcode': 'pickcode-a',
            },
            'target': {
                'id': 'file-library', 'name': '测试电影.2026.mkv', 'path': target_path,
                'size': 200, 'pickcode': 'pickcode-library',
            },
            'targetFolder': target_folder, 'rule': 'size', 'keptExisting': True,
            'decision': decision,
            'deletions': [{
                'id': 'file-a', 'name': 'raw.mkv', 'path': '/incoming/raw.mkv',
                'size': 100, 'pickcode': 'pickcode-a',
            }],
            'removed': ['/incoming/raw.mkv'],
        })
        return final_result(intent)

    engine.organizer.organize_task_file = AsyncMock(side_effect=organize)
    with pytest.raises(DeliveryContextError,match="replacement_forbidden"):
        asyncio.run(engine._organize(task))
    organized=engine.store.get_task(task['id'])
    assert organized["cloud_file_id"]=="file-a"
    assert organized["delivery_receipt_id"] is None


def test_fill_cannot_authorize_delete(delivery, monkeypatch):

    conn, engine, _root, _subscription = delivery
    engine.config.organizeDedupeRule = 'size'
    task = ready_task(delivery)
    task = engine.store.set_fields(
        task['id'], state='pending_organize', cloud_path='/incoming/raw.mkv',
        transferred_cloud_file_id=None,
    )
    target_folder = '/Media/电影/测试电影 (2026) {tmdb-901}'
    library = CloudFile(
        'file-library', '测试电影.2026.mkv', f'{target_folder}/测试电影.2026.mkv',
        200, False, pickcode='pickcode-library',
    )
    source = CloudFile(
        'file-a', 'raw.mkv', '/incoming/raw.mkv', 100, False,
        pickcode='pickcode-a',
    )
    deleted = False
    drive = Mock()
    drive.ensure_dir_id = AsyncMock(return_value='target-cid')

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == target_folder:
            return [library]
        if path == '/incoming':
            return [] if deleted else [source]
        return []

    async def delete(file_id, *_args):
        nonlocal deleted
        assert file_id == source.id
        deleted = True
        engine.config.targetDir = '/Changed'

    drive.list = AsyncMock(side_effect=listing)
    drive.delete_file_id = AsyncMock(side_effect=delete)
    drive.rename_file = AsyncMock()
    drive.move_file_id = AsyncMock()
    drive.invalidate_directory_cache = Mock()
    monkeypatch.setattr(engine, '_drive', lambda _drive_id: ({'id': 'drive-a'}, drive))

    with pytest.raises(FileExistsError,match="洗版"):
        asyncio.run(engine.process(task))
    assert not deleted
    drive.delete_file_id.assert_not_awaited()
    drive.rename_file.assert_not_awaited()
    drive.move_file_id.assert_not_awaited()
    assert engine.store.get_task(task["id"])["delivery_receipt_id"] is None


def test_move_then_hold_retries_from_target_without_a_second_move(delivery, monkeypatch):
    conn, engine, _root, _subscription = delivery
    task = ready_task(delivery)
    task = engine.store.set_fields(
        task['id'], state='pending_organize', cloud_path='/incoming/raw.mkv',
        transferred_cloud_file_id=None,
    )
    target_folder = '/Media/电影/测试电影 (2026) {tmdb-901}'
    target_name = '测试电影.2026.mkv'
    target_path = f'{target_folder}/{target_name}'
    renamed = False
    moved = False
    drive = Mock()
    drive.ensure_dir_id = AsyncMock(return_value='target-cid')

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == target_folder:
            return [CloudFile(
                'file-a', target_name, target_path, 100, False, pickcode='pickcode-a',
            )] if moved else []
        if path == '/incoming' and not moved:
            name = target_name if renamed else 'raw.mkv'
            return [CloudFile(
                'file-a', name, f'/incoming/{name}', 100, False, pickcode='pickcode-a',
            )]
        return []

    async def rename(_file_id, _name):
        nonlocal renamed
        renamed = True

    async def move(_file_id, _target_cid):
        nonlocal moved
        moved = True
        engine.config.targetDir = '/Changed'

    drive.list = AsyncMock(side_effect=listing)
    drive.delete_file_id = AsyncMock()
    drive.rename_file = AsyncMock(side_effect=rename)
    drive.move_file_id = AsyncMock(side_effect=move)
    drive.invalidate_directory_cache = Mock()
    monkeypatch.setattr(engine, '_drive', lambda _drive_id: ({'id': 'drive-a'}, drive))

    with pytest.raises(DeliveryContextError) as raised:
        asyncio.run(engine.process(task))
    engine._persist_task_failure(task, raised.value)
    assert moved and drive.move_file_id.await_count == 1
    assert engine.store.get_task(task['id'])['organizer_intent_json']

    engine.config.targetDir = '/Media'
    resumed = engine.retry_task(task['id'])
    asyncio.run(engine.process(resumed))
    organized = engine.store.get_task(task['id'])
    assert organized['state'] == 'pending_strm'
    assert drive.rename_file.await_count == 1 and drive.move_file_id.await_count == 1
    asyncio.run(engine.process(organized))
    assert engine.store.get_task(task['id'])['state'] == 'completed'
    assert conn.execute(
        'SELECT cloud_file_id FROM asset_delivery_receipt WHERE task_id=?', (task['id'],),
    ).fetchone()[0] == 'file-a'


def test_crash_after_file_publish_reuses_intent_without_provider_submit(delivery, monkeypatch):
    conn, engine, _root, _subscription = delivery
    task = ready_task(delivery)
    real_commit = AssetDelivery.commit
    monkeypatch.setattr(AssetDelivery, 'commit', lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError('crash')))
    with pytest.raises(RuntimeError, match='crash'):
        asyncio.run(engine.process(task))
    path = Path(engine.config.localMediaRoot) / '电影/Test/Movie.strm'
    before = path.stat().st_mtime_ns
    assert engine.store.get_task(task['id'])['state'] == 'generating_strm'
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 0
    monkeypatch.setattr(AssetDelivery, 'commit', real_commit)
    assert engine.store.recover_expired_leases() >= 1
    asyncio.run(engine.process(engine.store.get_task(task['id'])))
    assert engine.store.get_task(task['id'])['state'] == 'completed'
    assert path.stat().st_mtime_ns == before
    assert conn.execute('SELECT COUNT(*) FROM artifact_write_intent').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 1


def test_shared_intent_cannot_complete_a_claimant_with_changed_context(delivery, monkeypatch):
    conn, engine, _root, subscription = delivery
    first = ready_task(delivery)
    real_commit = AssetDelivery.commit
    monkeypatch.setattr(AssetDelivery, 'commit', lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError('crash')))
    with pytest.raises(RuntimeError, match='crash'):
        asyncio.run(engine.process(first))
    monkeypatch.setattr(AssetDelivery, 'commit', real_commit)
    first = engine.store.get_task(first['id'])
    # Two overlapping subscription sources converge on the same frozen task
    # identity and file. Simulate a second claimant recovering the first write.
    other = {**subscription, 'id':'overlap-sub', 'tmdb_id':902}
    engine.subscription_repo.add(other)
    with conn:
        conn.execute(
            """INSERT INTO pipeline_task
               (id,subscription_id,tmdb_id,media_kind,title,season,episode,state,created_at,updated_at,
                completion_policy,asset_delivery_status,frozen_cloud_root,delivery_context_json,
                cloud_drive_id,cloud_file_id,transferred_cloud_file_id,cloud_path,pickcode,transfer_job_id)
               SELECT 'overlap-task','overlap-sub',tmdb_id,media_kind,title,season,episode,'pending_strm',
                      created_at,updated_at,completion_policy,'not_started',frozen_cloud_root,
                      delivery_context_json,cloud_drive_id,cloud_file_id,transferred_cloud_file_id,
                      cloud_path,pickcode,transfer_job_id
               FROM pipeline_task WHERE id=?""", (first['id'],),
        )
        conn.execute('INSERT INTO transfer_job_task VALUES (?,?)', (first['transfer_job_id'],'overlap-task'))
    invalid = json.loads(first['delivery_context_json'])
    invalid['signing_key_sha256'] = '0' * 64
    engine.store.set_fields(first['id'], delivery_context_json=json.dumps(invalid))
    with pytest.raises(DeliveryContextError, match='delivery_key_changed'):
        asyncio.run(engine.process(engine.store.get_task('overlap-task')))
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM pipeline_task WHERE state='completed'").fetchone()[0] == 0


def test_history_clear_cannot_discard_unsettled_new_task(delivery):
    conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    with pytest.raises(ValueError, match='未结算'):
        engine.store.clear_subscription_history(subscription['id'])
    assert engine.store.get_task(task['id'])['history_hidden_at'] is None
    assert conn.execute('SELECT COUNT(*) FROM pipeline_task').fetchone()[0] == 1


def test_pipeline_cancel_uses_the_atomic_reservation_boundary(delivery):
    conn, engine, root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    task = engine.store.set_fields(task['id'], state='pending_transfer')
    decision = DeliveryReservationService(conn).reserve(ReservationRequest(
        task_id=task['id'], root_id=root['id'], binding_version=1, drive_id='drive-a',
        media_kind='movie', tmdb_id=901, season=None, episode=None, source_sha256='a' * 64,
    ))
    assert engine.store.cancel(task['id'])['state'] == 'cancelled'
    assert engine.store.cancel(task['id'])['state'] == 'cancelled'
    assert conn.execute('SELECT state FROM delivery_reservation_claim WHERE reservation_id=?', (decision.reservation.id,)).fetchone()[0] == 'cancelled'
    assert conn.execute("SELECT COUNT(*) FROM pipeline_event WHERE task_id=? AND stage='cancel'", (task['id'],)).fetchone()[0] == 1


def test_malformed_context_and_unknown_policy_never_enter_legacy_confirmation(delivery):
    _conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    context = json.loads(task['delivery_context_json'])
    context['drive_id'] = []
    task = engine.store.set_fields(task['id'], delivery_context_json=json.dumps(context))
    with pytest.raises(DeliveryContextError, match='delivery_context_invalid'):
        asyncio.run(engine.process(task))
    task = engine.store.set_fields(task['id'], completion_policy='future_policy', state='pending_delivery')
    with pytest.raises(DeliveryContextError, match='delivery_policy_unknown'):
        asyncio.run(engine.process(task))


def test_delivery_config_persists_and_requires_bounded_scope():
    config = AppConfig(assetDelivery={'enabled':False})
    assert config.to_dict()['assetDelivery'] == {'enabled':False}
    for value in ({'enabled':True}, {'enabled':'yes'}, {'enabled':True,'rootId':'r','driveId':'d','kind':'tv','tmdbId':True}):
        with pytest.raises(DeliveryContextError):
            prepare_delivery_config(value)


def test_drive_deletion_blocks_frozen_and_failed_tasks_and_preserves_receipts(delivery):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.integrations import create_router

    conn, engine, _, subscription = delivery
    with conn:
        conn.execute("UPDATE cloud_drive_instance SET is_default=1 WHERE id='drive-a'")
        conn.execute("INSERT INTO pan115_capability_probe(drive_id,updated_at) VALUES ('drive-a',CURRENT_TIMESTAMP)")
        conn.execute("INSERT INTO pan115_runtime_state(drive_id,updated_at) VALUES ('drive-a',CURRENT_TIMESTAMP)")
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(db_cloud_repo=engine.drive_repo)))
    task, _ = engine.store.create_task(subscription)
    assert task['cloud_drive_id'] is None
    with TestClient(app) as client:
        url = '/api/v1/drives/drive-a'
        for state in ('pending_search', 'failed'):
            engine.store.set_fields(task['id'], state=state)
            denied = client.delete(url)
            assert denied.status_code == 409
            assert task['title'] in denied.json()['detail']
            assert engine.drive_repo.fetch_all()[0]['configs']['cookie'] == 'test-private-cookie'

        engine.store.set_fields(task['id'], state='cancelled')
        asyncio.run(engine._generate_strm(ready_task(delivery)))
        receipt = dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone())
        assert client.delete(url).status_code == 200
        assert client.delete(url).status_code == 200
        assert engine.drive_repo.fetch_all() == []
        assert not conn.execute('SELECT 1 FROM cloud_drive_config WHERE drive_id=?', ('drive-a',)).fetchone()
        assert not conn.execute("SELECT 1 FROM pan115_capability_probe WHERE drive_id='drive-a'").fetchone()
        assert not conn.execute("SELECT 1 FROM pan115_runtime_state WHERE drive_id='drive-a'").fetchone()
        assert dict(conn.execute('SELECT * FROM asset_delivery_receipt').fetchone()) == receipt
        assert engine.store.get_transfer(receipt['transfer_job_id'])['state'] == 'completed'


def test_removed_drive_cannot_be_bound_from_a_stale_selection(delivery):
    from app.db import CloudDriveRepo, Database

    conn, engine, _, subscription = delivery
    context = engine._capture_delivery_context(subscription, 0, 0)
    other = Database.connect()
    try:
        CloudDriveRepo(other).delete(context.drive_id)
    finally:
        other.close()
    engine.store.delivery_context_factory = lambda *args: context
    with pytest.raises(ValueError, match='云盘已移除'):
        engine.store.create_task(subscription)
    engine.store.delivery_context_factory = None
    task, _ = engine.store.create_task(subscription)
    url = 'https://115.com/s/fixture'
    with pytest.raises(ValueError, match='云盘已移除'):
        engine.store.create_manual_transfer(url, context.drive_id, '/incoming', [task['id']], ['file'])
    with pytest.raises(ValueError, match='云盘已移除'):
        engine.store.find_or_create_transfer(task['id'], url, context.drive_id, '/incoming')
    assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0] == 0


def test_legacy_pending_transfer_protects_only_its_own_drive(delivery):
    from app.repositories import DriveInUseError

    _, engine, _, subscription = delivery
    engine.store.delivery_context_factory = None
    task, _ = engine.store.create_task(subscription)
    transfer = engine.store.find_or_create_transfer(task['id'], 'https://115.com/s/test', 'drive-a', '/incoming')
    engine.store.set_fields(task['id'], state='cancelled')
    repo = engine.drive_repo
    repo.add({'id': 'unused', 'name': '备用', 'kind': 'pan115'})
    repo.delete('unused')
    with pytest.raises(DriveInUseError, match=transfer['id']):
        repo.delete('drive-a')
    engine.store.update_transfer(transfer['id'], state='completed')
    repo.delete('drive-a')
    assert engine.store.get_transfer(transfer['id'])['drive_id'] == 'drive-a'


@pytest.mark.parametrize(('kind', 'metadata'), [
    ('strm_generate', {'inventoryContext': {'driveId': 'drive-a'}}),
    ('temp_import_apply', {'executionDriveId': 'drive-a'}),
    ('strm_video_sizes', {'credentials': {'drive-a': 'digest'}}),
])
def test_background_job_blocks_drive_removal_until_finished(delivery, kind, metadata):
    from app.job_center.store import JobStore
    from app.repositories import DriveInUseError

    conn, engine, _, _ = delivery
    jobs = JobStore(conn)
    job = jobs.enqueue(module='system', kind=kind, title='媒体维护', source='manual', metadata=metadata)['job']
    with pytest.raises(DriveInUseError, match=job['id']):
        engine.drive_repo.delete('drive-a')
    with conn:
        conn.execute("UPDATE job_run SET state='failed' WHERE id=?", (job['id'],))
    engine.drive_repo.delete('drive-a')
    with pytest.raises(ValueError, match='云盘已移除'):
        jobs.enqueue(module='system', kind=kind, title='媒体维护', source='manual', metadata=metadata)
    with pytest.raises(ValueError, match='云盘已移除'):
        jobs.retry(job['id'])
    assert jobs.get(job['id'])['state'] == 'failed'


def test_delete_rechecks_after_another_connection_binds_the_drive(delivery):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.db import CloudDriveRepo, Database
    from app.repositories import DriveInUseError

    conn, engine, _, subscription = delivery
    engine.store.delivery_context_factory = None
    task, _ = engine.store.create_task(subscription)
    attempting_delete = Event()

    def remove():
        other = Database.connect()
        try:
            other.set_trace_callback(lambda sql: attempting_delete.set() if sql == 'BEGIN IMMEDIATE' else None)
            CloudDriveRepo(other).delete('drive-a')
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with conn:
            conn.execute("UPDATE pipeline_task SET cloud_drive_id='drive-a' WHERE id=?", (task['id'],))
            result = pool.submit(remove)
            assert attempting_delete.wait(5)
        with pytest.raises(DriveInUseError):
            result.result(timeout=5)
    assert engine.drive_repo.fetch_all()[0]['id'] == 'drive-a'


@pytest.mark.parametrize("interrupt", [False, True])
def test_v6_cold_upgrade_preserves_v561_delivery_and_unconfirmed_request(tmp_path, monkeypatch, request, interrupt):
    """Rehearse the production migration on synthetic historical facts only."""
    from contextlib import closing
    import sqlite3

    from app import migrations
    from app.db import Database

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from nas_migration import CHECKPOINT, migrate, preflight

    with monkeypatch.context() as baseline:
        previous = [migration for migration in migrations.discover() if migration[0] <= 124]
        baseline.setattr(migrations, "discover", lambda: previous)
        baseline_delivery = request.getfixturevalue("delivery")
    conn, engine, _, _ = baseline_delivery
    archived = ready_task(baseline_delivery)
    waiting = movie_subscription("unconfirmed-movie")
    waiting.update(tmdb_id=911, release_date="2026-01-01")
    engine.subscription_repo.add(waiting)
    task, created = engine.store.create_task(waiting)
    assert created
    context = engine._asset_delivery_context(task)
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/synthetic-original", "drive-a", context.transfer_target_dir,
    )
    engine.store.update_transfer(
        transfer["id"], state="failed", receive_phase="failed",
        failure_code="provider_unconfirmed", submitted_at="2026-12-16T23:00:00+00:00",
    )
    engine.store.set_fields(task["id"], state="failed", failure_code="provider_unconfirmed")

    asyncio.run(engine._generate_strm(archived))
    assert engine.store.get_task(archived["id"])["state"] == "completed"
    receipt = dict(conn.execute("SELECT * FROM asset_delivery_receipt").fetchone())
    local = Path(engine.config.localMediaRoot) / receipt["path"]
    payload = local.read_bytes()

    signing_bytes = AppPaths.STRM_KEY.read_bytes()
    tables = (
        "pipeline_task", "transfer_job", "transfer_job_task", "asset_delivery_receipt",
        "asset_version", "asset_root", "media_asset", "delivery_reservation",
        "delivery_reservation_claim", "delivery_transfer_submit_guard", "artifact_write_intent",
    )
    historical = {table: tuple(map(tuple, conn.execute(f"SELECT * FROM {table}"))) for table in tables}
    assert not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='cloud_file'",
    ).fetchone()
    revision = "a" * 40
    proof = preflight(tmp_path, revision, "v6.0.0")
    assert proof.state == "ready", proof.model_dump()
    assert proof.pendingMigrations == ["v125_resource_management", "v126_prior_download_reuse", "v127_upgrade_preview_options", "v128_upgrade_acquisition", "v129_media_specs_evidence", "v130_automatic_upgrade_budget", "v131_upgrade_acquisition_members", "v132_cloud_directory_intent", "v133_upgrade_rule_checks", "v134_external_atom_manifest", "v135_external_enclosure_manifest", "v136_inventory_display_evidence", "v137_manual_wash_batches", "v138_manual_wash_execution", "v139_manual_wash_acquisition", "v140_manual_wash_followups", "v141_console_account", "v142_transfer_request_evidence", "v143_transfer_observations"]
    rollback = tmp_path / "rollback-rehearsal.sqlite"
    with closing(sqlite3.connect(rollback)) as copy:
        conn.backup(copy)
    Database.close_connection()
    if interrupt:
        # Emulate a process stop after the checkpoint has been persisted. The
        # untouched base copy is not overwritten by the target's resume.
        with monkeypatch.context() as crashed:
            def stop_before_apply(*_args, **_kwargs):
                raise KeyboardInterrupt("synthetic restart")
            crashed.setattr(Database, "initialize", stop_before_apply)
            with pytest.raises(KeyboardInterrupt):
                migrate(tmp_path, revision, "v6.0.0")
        before = tmp_path / CHECKPOINT / "before.sqlite"
        assert before.is_file()
        assert migrate(tmp_path, "b"*40, "v6.0.0").code == "migration_checkpoint_mismatch"
        with closing(sqlite3.connect(before)) as retained:
            for table, records in historical.items():
                assert tuple(map(tuple,retained.execute(f"SELECT * FROM {table}"))) == records
    applied = migrate(tmp_path, revision, "v6.0.0")
    assert applied.state == "succeeded", applied.model_dump()
    assert bool(applied.resumed) is interrupt
    assert not (tmp_path / CHECKPOINT).exists()
    with closing(sqlite3.connect(tmp_path / "automedia.sqlite")) as migrated:
        assert migrated.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert not migrated.execute("PRAGMA foreign_key_check").fetchall()
        for table, records in historical.items():
            assert tuple(map(tuple, migrated.execute(f"SELECT * FROM {table}"))) == records
        for table in ("upgrade_rule", "cloud_file", "recycle_entry", "cloud_operation"):
            assert migrated.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    assert local.read_bytes() == payload
    assert AppPaths.STRM_KEY.read_bytes() == signing_bytes
    with closing(sqlite3.connect(rollback)) as restored:
        assert restored.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert not restored.execute("PRAGMA foreign_key_check").fetchall()
        assert restored.execute(
            "SELECT 1 FROM schema_migration WHERE version='v124_source_numbering_review'",
        ).fetchone()
        assert not restored.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_file'").fetchone()
        for table, records in historical.items():
            assert tuple(map(tuple,restored.execute(f"SELECT * FROM {table}"))) == records


@pytest.mark.parametrize("lost", ["rename", "move"])
def test_organizer_ambiguous_write_waits_for_visibility_without_replay(delivery, monkeypatch, lost):
    from app.services.pan115 import Pan115DirectoryError

    conn, engine, _, _ = delivery
    task = ready_task(delivery)
    task = engine.store.set_fields(
        task["id"], state="pending_organize", cloud_path="/incoming/raw.mkv",
        transferred_cloud_file_id=None,
    )
    task_id = task["id"]
    dest = "/Media/电影/测试电影 (2026) {tmdb-901}"
    final_name = "测试电影.2026.mkv"
    hidden = True
    renamed = moved = False

    async def list_remote(folder, **_):
        shown_moved = moved and (lost != "move" or not hidden)
        shown_renamed = renamed and (lost != "rename" or not hidden)
        if folder == dest and shown_moved:
            return [CloudFile("file-a", final_name, dest + "/" + final_name, 100, False, pickcode="pickcode-a")]
        if folder == "/incoming" and not shown_moved:
            name = final_name if shown_renamed else "raw.mkv"
            return [CloudFile("file-a", name, "/incoming/" + name, 100, False, pickcode="pickcode-a")]
        return []

    async def rename(*_):
        nonlocal renamed
        renamed = True
        if lost == "rename":
            raise TimeoutError("response lost")

    async def move(*_):
        nonlocal moved
        moved = True
        if lost == "move":
            raise TimeoutError("response lost")

    drive = Mock(
        ensure_dir_id=AsyncMock(return_value="destination-cid"),
        list=AsyncMock(side_effect=list_remote), rename_file=AsyncMock(side_effect=rename),
        move_file_id=AsyncMock(side_effect=move),
    )
    monkeypatch.setattr(engine, "_drive", lambda _: ({"id": "drive-a"}, drive))

    with pytest.raises(TimeoutError):
        asyncio.run(engine.process(task))
    for _ in range(2):
        retry = engine.store.set_fields(task_id, state="pending_organize")
        with pytest.raises(Pan115DirectoryError, match="未重复"):
            asyncio.run(engine.process(retry))
        op = conn.execute("SELECT state FROM cloud_operation WHERE id=?", (f"subscription/{task_id}/{lost}",)).fetchone()
        assert op["state"] == "submitting"
        assert drive.rename_file.await_count == 1
        assert drive.move_file_id.await_count == (1 if lost == "move" else 0)
        assert not conn.execute("SELECT 1 FROM asset_delivery_receipt").fetchone()
    hidden = False
    retry = engine.store.set_fields(task_id, state="pending_organize")
    asyncio.run(engine.process(retry))
    assert engine.store.get_task(task_id)["state"] == "pending_strm"
    assert [(row["action"], row["state"]) for row in conn.execute(
        "SELECT action,state FROM cloud_operation ORDER BY action",
    )] == [("move", "verified"), ("rename", "verified")]
    assert drive.rename_file.await_count == drive.move_file_id.await_count == 1


@pytest.mark.parametrize("fault", [None, "different_fid", "changed_size", "kept_existing", "other_pickcode"])
def test_history_managed_requires_original_transfer_and_live_proof(delivery, monkeypatch, fault):
    from types import SimpleNamespace
    from app.application import historical_assets
    from app.application.asset_inventory import scan_root
    from app.services import strm

    conn, engine, root, _ = delivery
    key = AppPaths.STRM_KEY.read_bytes()
    monkeypatch.setattr(strm, "_signing_key", key)
    asyncio.run(engine._generate_strm(ready_task(delivery)))
    receipt = dict(conn.execute("SELECT * FROM asset_delivery_receipt").fetchone())
    local = Path(engine.config.localMediaRoot) / receipt["path"]
    (local.parent / "movie.nfo").write_text("<movie><tmdbid>901</tmdbid><title>Example</title></movie>")
    assert scan_root(conn, root["id"], signing_key=key)["status"] == "published"
    original = dict(id="file-a", path="/Temp/show.1080p.mkv", size=123, pickcode="pickcode-a")
    if fault == "other_pickcode":
        original["pickcode"] = "other"
    with conn:
        conn.execute("UPDATE transfer_job SET submitted_at=created_at,discovered_files_json=?",
                     (json.dumps([original]),))
        if fault == "kept_existing":
            conn.execute("UPDATE pipeline_task SET transferred_cloud_file_id='other'")
    remote = CloudFile("other" if fault == "different_fid" else "file-a", "Movie.mkv",
                       receipt["cloud_path"], 124 if fault == "changed_size" else 123, False,
                       pickcode="pickcode-a", parent_id="42")
    drive = SimpleNamespace(_get_dir_id=AsyncMock(return_value="42"),
                            list_bound_directory=AsyncMock(return_value=[remote]))
    engine.drive = lambda _: ({}, drive)
    cmd = SimpleNamespace(versionId=receipt["asset_version_id"], version=root["binding_version"],
                          ownership="system", operationId="test-history")
    args = (engine, receipt["asset_id"], cmd)
    if fault:
        with pytest.raises(ValueError):
            asyncio.run(historical_assets.inspect(*args))
        assert not conn.execute("SELECT 1 FROM cloud_file").fetchone()
        return
    inspected = asyncio.run(historical_assets.inspect(*args))
    with conn:
        historical_assets.bind(*args, inspected)
    f = conn.execute("SELECT * FROM cloud_file").fetchone()
    assert (f["ownership"], f["state"], f["transfer_id"]) == ("system", "delivered", receipt["transfer_job_id"])
    assert f["path"] == receipt["cloud_path"] and f["original_path"] == original["path"]
    assert conn.execute("SELECT owner FROM cloud_file_reference WHERE active=1").fetchone()[0] == cmd.versionId
    assert dict(conn.execute("SELECT * FROM asset_delivery_receipt").fetchone()) == receipt
    assert not conn.execute("SELECT 1 FROM recycle_entry").fetchone()

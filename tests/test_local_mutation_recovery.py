"""Exercise the real filesystem/SQLite crash boundary without replaying writes."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.application.asset_inventory import scan_root
from app.config import AppPaths
from app.services.filesystem_catalog.reader import CatalogReadError
from app.services.filesystem_catalog.store import CatalogStore
from app.services.local_media import LocalMediaWrites
from app.services.local_mutations import LocalMutationCoordinator, local_changes, recover_local_mutations
from app.services.strm import build_strm_url
from test_pipeline_engine import engine_for


@pytest.fixture
def local_library(tmp_path):
    conn, engine = engine_for(tmp_path)
    root = dict(conn.execute('SELECT * FROM asset_root').fetchone())
    path = Path(root['path']) / '电影' / 'Example {tmdb-1}' / 'one.strm'
    path.parent.mkdir(parents=True)
    path.write_text(build_strm_url('http://nas:11580', '/Media/电影/Example {tmdb-1}/one.mkv',
                                   'pick', 'drive', key=AppPaths.STRM_KEY.read_bytes()))
    assert scan_root(conn, root['id'], signing_key=AppPaths.STRM_KEY.read_bytes())['status'] == 'published'
    yield conn, engine, root, path
    conn.close()


@pytest.mark.parametrize('phase,expected', [('prepared', 'no_change'), ('written', 'applied'),
                                           ('deleted', 'applied'), ('settled', 'applied')])
def test_abrupt_process_exit_is_recovered_from_facts(local_library, phase, expected):
    conn, _, root, path = local_library
    database = next(row[2] for row in conn.execute('PRAGMA database_list') if row[1] == 'main')
    script = '''
import json, os, signal, sqlite3, sys
from pathlib import Path
from app.services.local_mutations import LocalMutationCoordinator
from app.services.filesystem_catalog.reader import RootReader
conn=sqlite3.connect(sys.argv[1]); conn.row_factory=sqlite3.Row
root=json.loads(sys.argv[2]); path=Path(sys.argv[3]); phase=sys.argv[4]
owner=LocalMutationCoordinator(conn,root,owner_id='crash-test')
intent=owner.prepare(path,'delete' if phase=='deleted' else 'write',payload=None if phase=='deleted' else b'new-data')
if phase in ('written','settled'):
    with RootReader(Path(root['path'])) as reader:
        reader.write_bytes(intent['path'],b'new-data',json.loads(intent['before_json']))
if phase=='deleted':
    with RootReader(Path(root['path'])) as reader:
        reader.unlink_unchanged(intent['path'],reader.read(intent['path'],65536))
if phase=='settled': owner.settle(intent)
os.kill(os.getpid(), signal.SIGKILL)
'''
    result = subprocess.run([sys.executable, '-c', script, database, json.dumps(root), str(path), phase],
                            capture_output=True, text=True, check=False)
    assert result.returncode == -9, result.stderr
    recovered = recover_local_mutations(conn, startup=True)
    assert recovered['pending'] == 0
    intent = dict(conn.execute('SELECT * FROM local_mutation_intent').fetchone())
    assert intent['state'] == expected
    latest = CatalogStore(conn).root(root['id'])
    published = CatalogStore(conn).scan(latest['published_scan_id'])
    assert latest['change_seq'] > published['base_change_seq']
    if phase == 'deleted':
        assert conn.execute('SELECT state FROM media_asset').fetchone()[0] == 'missing_confirmed'
        assert not path.exists()  # Recovery does not recreate or repeat a deletion.
    elif phase != 'prepared':
        assert path.read_bytes() == b'new-data'


def test_recovery_excludes_active_writer_and_scan_cannot_publish(local_library):
    conn, _, root, path = local_library
    owner = LocalMutationCoordinator(conn, root)
    intent = owner.prepare(path, 'write', payload=b'after')
    try:
        assert recover_local_mutations(conn)['checked'] == 0
        result = scan_root(conn, root['id'], signing_key=AppPaths.STRM_KEY.read_bytes())
        assert (result['status'], result['reason']) == ('rejected', 'local_mutation_pending')
        assert local_changes(conn, root['id'])['pendingCount'] == 1
    finally:
        owner.release(intent['id'])
    assert recover_local_mutations(conn)['checked'] == 1
    assert conn.execute('SELECT state FROM local_mutation_intent').fetchone()[0] == 'no_change'


def test_recovery_preserves_unexpected_replacement_and_reports_conflict(local_library):
    conn, _, root, path = local_library
    owner = LocalMutationCoordinator(conn, root)
    intent = owner.prepare(path, 'delete')
    owner.release(intent['id'])
    path.write_bytes(b'other owner replacement')
    recover_local_mutations(conn)
    assert path.read_bytes() == b'other owner replacement'
    details = local_changes(conn, root['id'])
    assert details['pendingCount'] == 0
    assert details['recentConflicts'][0]['errorCode'] == 'local_mutation_file_changed'
    assert conn.execute('SELECT state FROM media_asset').fetchone()[0] == 'present'


def test_frozen_binding_does_not_follow_config_change_or_rebind(local_library):
    conn, engine, root, path = local_library
    writes = LocalMediaWrites(conn, engine.config)
    engine.config.localMediaRoot = '/unrelated/new-root'
    writes.write_text(path, path.read_text())
    assert writes.root_id == root['id']
    owner = LocalMutationCoordinator(conn, root)
    intent = owner.prepare(path, 'delete')
    owner.release(intent['id'])
    with conn:
        conn.execute('UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?', (root['id'],))
    before_seq = CatalogStore(conn).root(root['id'])['change_seq']
    recover_local_mutations(conn)
    assert path.exists()
    assert CatalogStore(conn).root(root['id'])['change_seq'] == before_seq
    assert local_changes(conn, root['id'])['recentConflicts'][0]['errorCode'] == 'root_binding_changed'


def test_symlink_predecessor_is_never_followed(local_library, tmp_path):
    conn, engine, _, path = local_library
    outside = tmp_path / 'outside.strm'
    outside.write_bytes(b'outside')
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(CatalogReadError):
        LocalMediaWrites(conn, engine.config).write_text(path, 'changed')
    assert outside.read_bytes() == b'outside'
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()


def test_local_prepare_excludes_existing_delivery_reservation(local_library):
    conn, _, root, path = local_library
    relative = path.relative_to(root['path']).as_posix()
    with conn:
        conn.execute("""INSERT INTO artifact_write_intent
            (id,root_id,path,cloud_root,binding_version,prepared_change_seq,expected_sha256,
            expected_size,drive_id,cloud_path,cloud_file_id,pickcode_sha256,state,created_at)
            VALUES ('delivery',?,?, '/Media',1,99,?,3,'drive','/Media/a.mkv','file',?,'prepared','now')""",
            (root['id'], relative, 'a' * 64, 'b' * 64))
    with pytest.raises(CatalogReadError, match='local_mutation_path_busy'):
        LocalMutationCoordinator(conn, root).prepare(path, 'delete')
    assert path.exists()
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()


def test_confirmed_delete_does_not_mark_newer_asset_version_missing(local_library):
    conn, _, root, path = local_library
    owner = LocalMutationCoordinator(conn, root)
    intent = owner.prepare(path, 'delete')
    owner.release(intent['id'])
    asset = dict(conn.execute('SELECT * FROM media_asset').fetchone())
    version = dict(conn.execute('SELECT * FROM asset_version').fetchone())
    with conn:
        conn.execute('INSERT INTO asset_version VALUES (?,?,?,?,?,?)',
                     ('new-version', asset['id'], 'changed-fingerprint', version['observation_json'],
                      version['scan_id'], version['created_at']))
        conn.execute("UPDATE media_asset SET current_version_id='new-version'")
    path.unlink()
    recover_local_mutations(conn)
    assert conn.execute('SELECT state FROM media_asset').fetchone()[0] == 'present'


def test_pending_owner_lease_is_not_recovered_even_from_an_old_session(local_library):
    from datetime import timedelta
    from app.job_center.store import JobStore
    from app.pipeline_store import iso, utcnow

    conn, _, root, path = local_library
    jobs = JobStore(conn)
    queued = jobs.enqueue(module='system', kind='strm_rebuild', title='owner', source='manual')
    job = jobs.acquire_for_lane('system')
    assert job['id'] == queued['job']['id']
    owner = LocalMutationCoordinator(conn, root, owner_id=job['id'])
    intent = owner.prepare(path, 'delete')
    owner.release(intent['id'])
    with conn:
        conn.execute("UPDATE local_mutation_intent SET owner_session='previous-process'")
    assert recover_local_mutations(conn, startup=True)['checked'] == 0
    assert path.exists()
    with conn:
        conn.execute('UPDATE job_run SET lease_until=? WHERE id=?', (iso(utcnow() - timedelta(seconds=1)), job['id']))
    assert recover_local_mutations(conn)['checked'] == 1
    assert conn.execute('SELECT state FROM local_mutation_intent').fetchone()[0] == 'no_change'


def test_dirty_scan_duty_ignores_reason_and_periodic_setting_with_backoff(local_library):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.job_center import JobCenter
    from app.pipeline_store import utcnow

    conn, engine, root, path = local_library
    LocalMediaWrites(conn, engine.config).write_text(path, path.read_text())
    with conn:
        conn.execute("UPDATE asset_root SET reason='scan_incomplete'")
        conn.execute('UPDATE asset_scan_schedule SET enabled=0')
    center = JobCenter(conn, engine, SimpleNamespace())
    now = utcnow()
    assert center.asset_catalog.enqueue_due(now) == 1
    job = center.store.acquire_for_lane('system')
    assert job['kind'] == 'asset_inventory_scan'
    center.store.finish(job['id'], 'failed', 'unavailable')
    assert center.asset_catalog.enqueue_due(now + timedelta(seconds=1)) == 0
    assert center.asset_catalog.enqueue_due(now + timedelta(seconds=31)) == 1
    assert conn.execute('SELECT COUNT(*) FROM job_run WHERE kind=?', ('asset_inventory_scan',)).fetchone()[0] == 2


def test_oversized_local_payload_is_rejected_before_reservation(local_library):
    from app.services.local_mutations import MAX_LOCAL_BYTES
    conn, _, root, path = local_library
    before = path.read_bytes()
    with pytest.raises(CatalogReadError, match='file_too_large'):
        LocalMutationCoordinator(conn, root).prepare(path, 'write', payload=b'x' * (MAX_LOCAL_BYTES + 1))
    assert path.read_bytes() == before
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()


def test_delivery_prepare_excludes_local_claim(local_library):
    from app.application.asset_delivery import AssetDelivery, AssetDeliveryError
    from app.contracts.asset_delivery import DeliveryRequest

    conn, _, root, path = local_library
    owner = LocalMutationCoordinator(conn, root)
    intent = owner.prepare(path, 'delete')
    try:
        request = DeliveryRequest(task_id='unused', root_id=root['id'],
            relative_path=path.relative_to(root['path']).as_posix(), frozen_cloud_root='/Media',
            binding_version=1, transfer_job_id='unused', expected_sha256='a' * 64, expected_size=3)
        with pytest.raises(AssetDeliveryError, match='delivery_path_busy'):
            AssetDelivery(conn).prepare(request)
    finally:
        owner.release(intent['id'])


def test_explicit_predecessor_and_absent_cas_do_not_overwrite_replacements(local_library):
    from app.services.filesystem_catalog.reader import RootReader
    conn, engine, root, path = local_library
    writes = LocalMediaWrites(conn, engine.config)
    with RootReader(Path(root['path'])) as reader:
        before = reader.read(path.relative_to(root['path']).as_posix(), 65536)
    path.write_bytes(b'external replacement')
    with pytest.raises(CatalogReadError, match='file_changed_before_mutation'):
        writes.write_text(path, 'must not publish', expected=before)
    with pytest.raises(CatalogReadError, match='file_changed_before_mutation'):
        writes.write_text(path, 'must not publish', expected=None)
    assert path.read_bytes() == b'external replacement'
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()
    missing = path.with_name('new.nfo')
    writes.write_text(missing, '<movie/>', expected=None)
    assert missing.read_text() == '<movie/>'


def test_automatic_dirty_scan_retries_same_job_without_terminal_churn(local_library, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.job_center import JobCenter, _JobDeferred
    import app.job_center.asset_jobs as asset_jobs

    conn, engine, root, path = local_library
    LocalMediaWrites(conn, engine.config).write_text(path, path.read_text())
    center = JobCenter(conn, engine, SimpleNamespace())
    queued = center.asset_catalog.enqueue_scan(root['id'], 'local_mutation')
    sequence = CatalogStore(conn).root(root['id'])['change_seq']
    monkeypatch.setattr(asset_jobs, 'scan_root', lambda *_args, **_kwargs: {
        'status': 'rejected', 'reason': 'root_unavailable', 'base_change_seq': sequence,
    })
    for _ in range(2):
        job = center.store.get(queued['jobId'])
        with pytest.raises(_JobDeferred):
            asyncio.run(center._execute(job))
        result = center.store.get(queued['jobId'])
        assert result['state'] == 'waiting_retry' and result['next_run_at']
        assert result['completed_at'] is None
    assert conn.execute("SELECT COUNT(*) FROM job_run WHERE kind='asset_inventory_scan'").fetchone()[0] == 1


def test_repeated_cancellation_drains_the_file_owner(local_library):
    import asyncio
    import threading
    from app.file_work import filesystem_work

    conn = local_library[0]
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def operation(own, _stop):
        assert own is not conn
        started.set()
        release.wait(timeout=5)
        finished.set()

    async def run():
        task = asyncio.create_task(filesystem_work(conn, lambda: None, operation))
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done() and not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(run())


def test_explicit_takeover_keeps_the_predecessor_proof_for_non_utf8(local_library):
    from app.services.pan115 import CloudFile
    from app.services.strm_plan import build_plan

    conn, engine, root, path = local_library
    path.write_bytes(b'\xffother-player-pointer')
    cloud = CloudFile('cloud', 'one.mkv', '/Media/' + path.relative_to(root['path']).with_suffix('.mkv').as_posix(),
                      1024, False, pickcode='pick')
    entry = build_plan([cloud], target_root='/Media', local_root=Path(root['path']),
                       base_url=engine.config.redirectBaseURL, drive_id='drive').entries[0]
    assert entry.action == 'takeover' and entry.expected.data == b'\xffother-player-pointer'
    LocalMediaWrites(conn, engine.config).write_text(path, entry.content, expected=entry.expected)
    assert path.read_text() == entry.content


def test_plan_evidence_has_an_aggregate_budget_before_any_write(local_library):
    from app.services.pan115 import CloudFile
    from app.services.strm_plan import build_plan

    conn, engine, root, path = local_library
    second = path.with_name('two.strm')
    second.write_bytes(path.read_bytes())
    clouds = [CloudFile(str(index), target.with_suffix('.mkv').name,
                        '/Media/' + target.relative_to(root['path']).with_suffix('.mkv').as_posix(),
                        1024, False, pickcode='pick') for index, target in enumerate((path, second))]
    first = build_plan(clouds[:1], target_root='/Media', local_root=Path(root['path']),
                       base_url=engine.config.redirectBaseURL, drive_id='drive', orphan_root=path.parent)
    evidence = (len(first.entries[0].content.encode()) + first.entries[0].expected.size
                + len(str(path).encode()) + len(clouds[0].path.encode()))
    with pytest.raises(CatalogReadError, match='plan_limit_exceeded'):
        build_plan(clouds, target_root='/Media', local_root=Path(root['path']),
                   base_url=engine.config.redirectBaseURL, drive_id='drive', max_evidence_bytes=evidence + 1)
    assert path.read_bytes() == second.read_bytes()
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()


def test_scoped_followup_rejects_target_change_before_provider_and_dedup(local_library, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.job_center import JobCenter
    from app.job_center.inventory_context import freeze_inventory_context

    conn, engine, root, _path = local_library
    center = JobCenter(conn, engine, SimpleNamespace())
    context = freeze_inventory_context(engine.config, root, drive_id='drive')
    queued = center.enqueue_strm_generate(source='temp_organize', mode='apply', subpath='电影', inventory_context=context)
    engine.config.targetDir = '/different-account-folder'
    changed_context = freeze_inventory_context(engine.config, root, drive_id='drive')
    with pytest.raises(ValueError, match='followup_inventory_context_conflict'):
        center.enqueue_strm_generate(source='temp_organize', mode='apply', subpath='电影', inventory_context=changed_context)
    provider = AsyncMock(side_effect=AssertionError('must not list provider'))
    monkeypatch.setattr(engine, '_default_drive', lambda: ({'id': 'drive'}, SimpleNamespace(list=provider)))
    with pytest.raises(ValueError, match='followup_inventory_context_changed'):
        asyncio.run(center._strm_generate(center.store.get(queued['jobId'])))
    provider.assert_not_awaited()


def test_reboot_device_drift_preserves_inventory_context_and_mutation_recovery(local_library):
    from app.job_center.inventory_context import freeze_inventory_context, validate_inventory_context

    conn, engine, root, path = local_library
    new_context = freeze_inventory_context(engine.config, root, drive_id='drive')
    assert 'device' not in new_context['root']
    legacy_context = {
        **new_context,
        'root': {**new_context['root'], 'device': root['device'] + 99},
    }
    with conn:
        conn.execute('UPDATE asset_root SET device=device+1 WHERE id=?', (root['id'],))
    shifted = CatalogStore(conn).root(root['id'])
    validate_inventory_context(new_context, engine.config, shifted, drive_id='drive')
    validate_inventory_context(legacy_context, engine.config, shifted, drive_id='drive')
    tampered = {**legacy_context, 'root': {**legacy_context['root'], 'inode': root['inode'] + 1}}
    with pytest.raises(ValueError, match='followup_inventory_context_changed'):
        validate_inventory_context(tampered, engine.config, shifted, drive_id='drive')

    owner = LocalMutationCoordinator(conn, shifted)
    intent = owner.prepare(path, 'delete')
    owner.release(intent['id'])
    before = json.loads(intent['before_json'])
    before['device'] = before['device'] + 1
    with conn:
        conn.execute('UPDATE local_mutation_intent SET device=device+1, before_json=? WHERE id=?',
                     (json.dumps(before, sort_keys=True), intent['id']))
    assert recover_local_mutations(conn, startup=True)['checked'] == 1
    assert conn.execute('SELECT state FROM local_mutation_intent WHERE id=?', (intent['id'],)).fetchone()[0] == 'no_change'

    # Real file replacement across a device shift still reports conflict.
    second = owner.prepare(path, 'delete')
    owner.release(second['id'])
    before2 = json.loads(second['before_json'])
    before2['device'] = before2['device'] + 1
    with conn:
        conn.execute('UPDATE local_mutation_intent SET device=device+1, before_json=? WHERE id=?',
                     (json.dumps(before2, sort_keys=True), second['id']))
    path.write_bytes(b'external replacement after reboot')
    assert recover_local_mutations(conn, startup=True)['checked'] == 1
    row = conn.execute('SELECT state, error_code FROM local_mutation_intent WHERE id=?', (second['id'],)).fetchone()
    assert (row['state'], row['error_code']) == ('conflict', 'local_mutation_file_changed')


@pytest.mark.parametrize('alias', ['root', 'parent'])
def test_artwork_is_bound_to_root_but_does_not_invalidate_inventory(local_library, tmp_path, alias):
    conn, engine, root, path = local_library
    writes = LocalMediaWrites(conn, engine.config)
    before = CatalogStore(conn).root(root['id'])['change_seq']
    poster = path.with_name('poster.jpg')
    writes.write_artwork(poster, b'image')
    assert poster.read_bytes() == b'image'
    assert CatalogStore(conn).root(root['id'])['change_seq'] == before
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()
    aliased = Path(root['path']) if alias == 'root' else poster.parent
    aliased.rename(tmp_path / 'original-media')
    outside = tmp_path / 'outside'
    outside.mkdir()
    aliased.symlink_to(outside, target_is_directory=True)
    with pytest.raises(CatalogReadError):
        writes.write_artwork(poster, b'outside write forbidden')
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize('alias', ['root', 'parent'])
def test_orphan_artwork_cleanup_rejects_replaced_directory_aliases(local_library, tmp_path, alias):
    from app.services.scraper import MetadataScraper

    conn, engine, root, path = local_library
    writes = LocalMediaWrites(conn, engine.config)
    season = Path(root['path']) / 'Show' / 'Season 1'
    season.mkdir(parents=True)
    outside = tmp_path / 'outside-cleanup'
    if alias == 'root':
        aliased = Path(root['path'])
        outside_season = outside / 'Show' / 'Season 1'
    else:
        aliased = season
        outside_season = outside
    outside_season.mkdir(parents=True)
    image = outside_season / 'S01E01.jpg'
    image.write_bytes(b'outside preserve')
    nfo = outside_season / 'S01E01.nfo'
    nfo.write_text('<episodedetails/>')
    aliased.rename(tmp_path / 'old-directory')
    aliased.symlink_to(outside, target_is_directory=True)
    before = CatalogStore(conn).root(root['id'])['change_seq']
    with pytest.raises(CatalogReadError):
        MetadataScraper._prune_orphan_nfo(season, writes=writes)
    assert image.read_bytes() == b'outside preserve' and nfo.exists()
    assert CatalogStore(conn).root(root['id'])['change_seq'] == before
    assert not conn.execute('SELECT 1 FROM local_mutation_intent').fetchone()


def test_normal_orphan_artwork_cleanup_uses_no_image_journal(local_library):
    from app.services.scraper import MetadataScraper

    conn, engine, root, _path = local_library
    season = Path(root['path']) / 'Show' / 'Season 1'
    season.mkdir(parents=True)
    image = season / 'S01E01.jpg'
    image.write_bytes(b'image')
    nfo = season / 'S01E01.nfo'
    nfo.write_text('<episodedetails/>')
    removed = MetadataScraper._prune_orphan_nfo(season, writes=LocalMediaWrites(conn, engine.config))
    assert sorted(removed) == ['S01E01.jpg', 'S01E01.nfo']
    assert not image.exists() and not nfo.exists()
    rows = conn.execute('SELECT path,operation,state FROM local_mutation_intent').fetchall()
    assert len(rows) == 1 and rows[0]['path'].endswith('.nfo')
    assert (rows[0]['operation'], rows[0]['state']) == ('delete', 'applied')


def test_orphan_artwork_cleanup_refuses_an_image_symlink(local_library, tmp_path):
    from app.services.scraper import MetadataScraper

    conn, engine, root, _path = local_library
    season = Path(root['path']) / 'Show' / 'Season 1'
    season.mkdir(parents=True)
    outside = tmp_path / 'outside-image.jpg'
    outside.write_bytes(b'outside preserve')
    image = season / 'S01E01.jpg'
    image.symlink_to(outside)
    nfo = season / 'S01E01.nfo'
    nfo.write_text('<episodedetails/>')
    before = CatalogStore(conn).root(root['id'])['change_seq']
    with pytest.raises(CatalogReadError, match='not_regular_file'):
        MetadataScraper._prune_orphan_nfo(season, writes=LocalMediaWrites(conn, engine.config))
    assert image.is_symlink() and outside.read_bytes() == b'outside preserve' and nfo.exists()
    assert CatalogStore(conn).root(root['id'])['change_seq'] == before


def _orphan_request_app(library):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from app.db import StrmOrphanRepo
    from app.job_center import JobCenter
    from app.routes.system import create_router
    from app.services.strm_plan import build_plan

    conn, engine, root, _path = library
    preview = build_plan([], target_root='/Media', local_root=Path(root['path']),
                         base_url=engine.config.redirectBaseURL, drive_id='drive')
    StrmOrphanRepo(conn).replace_all('request-preview', preview.orphans)
    center = JobCenter(conn, engine, SimpleNamespace())
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(
        db_conn=SimpleNamespace(connection=lambda: conn), config=engine.config, api_jobs=center,
    )))
    return app, center


def test_orphan_http_file_owner_does_not_block_the_event_loop(local_library, monkeypatch):
    import asyncio
    import sqlite3
    import threading
    import httpx
    import app.routes.system as system
    import app.file_work as filesystem

    closed_threads = []

    class ObservedConnection(sqlite3.Connection):
        def close(self):
            closed_threads.append(threading.get_ident())
            super().close()

    def connect_owned(database):
        own = sqlite3.connect(database, factory=ObservedConnection)
        own.row_factory = sqlite3.Row
        own.execute('PRAGMA foreign_keys=ON')
        own.execute('PRAGMA busy_timeout=5000')
        return own

    monkeypatch.setattr(filesystem, 'catalog_connection', connect_owned)
    app, _center = _orphan_request_app(local_library)
    main_conn, _engine, _root, path = local_library
    main_thread = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    original, owners, owner_threads = system.delete_orphans, [], []

    def delayed(own, config, paths, **kwargs):
        assert own is not main_conn and threading.get_ident() != main_thread
        owners.append(own)
        owner_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=5)
        return original(own, config, paths, **kwargs)

    monkeypatch.setattr(system, 'delete_orphans', delayed)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            request = asyncio.create_task(client.post('/system/strm/orphans/delete', json={'paths': [str(path)]}))
            while not started.is_set():
                await asyncio.sleep(0.001)
            for _ in range(10):
                await asyncio.sleep(0)
            assert not request.done(), 'File work must leave the event loop responsive.'
            release.set()
            response = await request
            assert response.status_code == 200 and response.json() == {'deleted': 1, 'rejected': []}

    asyncio.run(run())
    assert owners and not path.exists()
    assert closed_threads == owner_threads


def test_orphan_http_cancellation_drains_thread_and_preserves_partial_scan_duty(local_library, monkeypatch):
    import asyncio
    import threading
    import httpx
    from app.db import StrmOrphanRepo
    from app.services.local_media import LocalMediaWrites

    conn, _engine, root, path = local_library
    second = path.with_name('two.strm')
    second.write_bytes(path.read_bytes())
    app, _center = _orphan_request_app(local_library)
    first_deleted, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = LocalMediaWrites.remove

    def pause_after_delete(owner, target, **kwargs):
        original(owner, target, **kwargs)
        first_deleted.set()
        release.wait(timeout=5)
        finished.set()

    monkeypatch.setattr(LocalMediaWrites, 'remove', pause_after_delete)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            request = asyncio.create_task(client.post('/system/strm/orphans/delete',
                json={'paths': [str(path), str(second)]}))
            while not first_deleted.is_set():
                await asyncio.sleep(0.001)
            request.cancel()
            await asyncio.sleep(0.01)
            request.cancel()
            await asyncio.sleep(0.01)
            assert not request.done() and not finished.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert finished.is_set()

    asyncio.run(run())
    assert not path.exists() and second.exists()
    assert [row['path'] for row in StrmOrphanRepo(conn).fetch_all()] == [str(second)]
    scan = conn.execute("SELECT target_id FROM job_run WHERE kind='asset_inventory_scan'").fetchone()
    assert scan and scan['target_id'] == root['id']
    assert conn.execute('SELECT state FROM local_mutation_intent').fetchone()[0] == 'applied'


@pytest.mark.parametrize('change', ['config', 'binding'])
def test_orphan_http_freezes_directory_before_starting_file_owner(local_library, monkeypatch, tmp_path, change):
    import asyncio
    import threading
    import httpx
    import app.routes.system as system

    conn, engine, root, path = local_library
    app, _center = _orphan_request_app(local_library)
    started, release = threading.Event(), threading.Event()
    original = system.delete_orphans
    outside = tmp_path / 'changed-root' / 'one.strm'
    outside.parent.mkdir()
    outside.write_bytes(b'preserve new root')

    def delayed(own, config, paths, **kwargs):
        started.set()
        release.wait(timeout=5)
        return original(own, config, paths, **kwargs)

    monkeypatch.setattr(system, 'delete_orphans', delayed)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            request = asyncio.create_task(client.post('/system/strm/orphans/delete', json={'paths': [str(path)]}))
            while not started.is_set():
                await asyncio.sleep(0.001)
            if change == 'config':
                engine.config.localMediaRoot = str(outside.parent)
            else:
                with conn:
                    conn.execute('UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?', (root['id'],))
            release.set()
            response = await request
            assert response.status_code == 200
            if change == 'config':
                assert response.json() == {'deleted': 1, 'rejected': []}
                assert not path.exists()
                assert conn.execute("SELECT target_id FROM job_run WHERE kind='asset_inventory_scan'").fetchone()[0] == root['id']
            else:
                assert response.json() == {'deleted': 0, 'rejected': [str(path)]}
                assert path.exists()
            assert outside.read_bytes() == b'preserve new root'

    asyncio.run(run())

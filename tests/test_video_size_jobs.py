"""Read-only size collection uses the runtime guard, frozen binding and private reports."""
import asyncio
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.application.asset_inventory import register_root, scan_root
from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.db import CloudDriveRepo, Database
from app.job_center import JobCenter, _JobDeferred
from app.job_center.video_size_jobs import report_path
from app.services.filesystem_catalog.store import CatalogStateError

KEY = b"size-jobs-signing-key-never-production"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / 'jobs.sqlite', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    root = tmp_path / 'media'
    folder = root / 'Movie {tmdb-9}'
    folder.mkdir(parents=True)
    sig = redirect_signature('/Media/a.mkv', 'pick1', 'drive1', KEY)
    raw = f'http://nas/redirect?path=/Media/a.mkv&pickcode=pick1&driveId=drive1&sig={sig}'.encode()
    (folder / 'a.strm').write_bytes(raw)
    key = tmp_path / 'key'
    key.write_bytes(KEY)
    monkeypatch.setattr(AppPaths, 'STRM_KEY', key)
    monkeypatch.setattr(AppPaths, 'ROOT', tmp_path / 'data')
    CloudDriveRepo(conn).add({'id': 'drive1', 'name': 'fixture', 'kind': 'pan115', 'configs': {'cookie': 'private-fixture-cookie'}})
    center = JobCenter(conn, SimpleNamespace(config=SimpleNamespace(localMediaRoot=str(root), jobRetentionDays=30)), SimpleNamespace())
    root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)['id']
    scan_root(conn, root_id, signing_key=KEY)
    yield center, root, root_id, raw
    conn.close()


def execute(center, job_id):
    return asyncio.run(center._execute(center.store.get(job_id)))


def test_enqueue_freezes_context_only_and_deduplicates(setup):
    center, root, root_id, raw = setup
    first = center.video_sizes.enqueue(root_id)
    assert center.video_sizes.enqueue(root_id)['jobId'] == first['jobId']
    job = center.store.get(first['jobId'])
    assert job['kind'] == 'strm_video_sizes' and job['mode'] == 'read_only'
    assert not report_path(first['jobId']).exists()
    assert 'private-fixture-cookie' not in job['metadata_json']
    assert center.video_sizes.view(root_id, first['jobId'])['ready'] is False
    assert next(root.rglob('*.strm')).read_bytes() == raw


def test_guarded_directory_listing_persists_immutable_evidence_without_activation(setup, monkeypatch):
    import app.job_center.video_size_jobs as jobs
    center, root, root_id, raw = setup
    calls = []
    class Client:
        async def list(self, path, *, strict, fresh):
            calls.append((path, strict, fresh))
            return [SimpleNamespace(id='file1', path='/Media/a.mkv', pickcode='pick1', size=123456789, is_directory=False)]
    def factory(instance, config, proxy):
        assert instance['id'] == 'drive1' and config['cookie'] == 'private-fixture-cookie' and proxy is None
        return Client()
    monkeypatch.setattr(jobs, 'make_drive_client', factory)
    result = center.video_sizes.enqueue(root_id)
    execute(center, result['jobId'])
    view = center.video_sizes.view(root_id, result['jobId'])
    report = view['report']
    assert report['complete'] and report['activated'] is False
    assert report['media_writes'] == report['cloud_writes'] == 0
    assert report['entries'][0]['video_size_bytes'] == 123456789
    assert report['entries'][0]['strm_sha256'] == hashlib.sha256(raw).hexdigest()
    assert calls == [('/Media', True, True)]
    path = report_path(result['jobId'])
    assert path.stat().st_mode & 0o777 == 0o600
    assert not (path.parent / 'active.json').exists()
    assert next(root.rglob('*.strm')).read_bytes() == raw
    saved = path.read_bytes()
    with pytest.raises(FileExistsError):
        jobs.save_report(result['jobId'], {})
    assert path.read_bytes() == saved


@pytest.mark.parametrize('change', ['credentials', 'binding', 'key'])
def test_changed_context_cannot_start_collection(setup, monkeypatch, change):
    import app.job_center.video_size_jobs as jobs
    center, _, root_id, _ = setup
    result = center.video_sizes.enqueue(root_id)
    if change == 'credentials':
        with center.conn:
            center.conn.execute("UPDATE cloud_drive_config SET value='rotated'")
    elif change == 'binding':
        with center.conn:
            center.conn.execute('UPDATE asset_root SET binding_version=binding_version+1')
    else:
        AppPaths.STRM_KEY.write_bytes(KEY + b'rotated')
    monkeypatch.setattr(jobs, 'make_drive_client', lambda *args: pytest.fail('must not create provider client'))
    with pytest.raises(CatalogStateError, match='size_account_or_binding_changed'):
        execute(center, result['jobId'])
    assert not report_path(result['jobId']).exists()


def test_incomplete_report_fails_and_never_activates(setup, monkeypatch):
    import app.job_center.video_size_jobs as jobs
    center, _, root_id, _ = setup
    class Client:
        async def list(self, path, *, strict, fresh):
            return []
    monkeypatch.setattr(jobs, 'make_drive_client', lambda *args: Client())
    result = center.video_sizes.enqueue(root_id)
    with pytest.raises(_JobDeferred):
        execute(center, result['jobId'])
    assert center.store.get(result['jobId'])['state'] == 'failed'
    report = json.loads(report_path(result['jobId']).read_text())
    assert not report['complete'] and len(report['issues']) == 1
    assert not (report_path(result['jobId']).parent / 'active.json').exists()
    with pytest.raises(KeyError):
        center.video_sizes.view('other-root', result['jobId'])


def test_selected_diagnostic_reads_only_named_directory_fresh_without_publication(setup, monkeypatch):
    center, root, root_id, raw = setup
    other = root / 'Other {tmdb-10}'
    other.mkdir()
    sig = redirect_signature('/Else/b.mkv', 'pick2', 'drive1', KEY)
    (other / 'b.strm').write_text(f'http://nas/redirect?path=/Else/b.mkv&pickcode=pick2&driveId=drive1&sig={sig}')
    calls = []

    class Client:
        async def list(self, path, *, strict, fresh):
            calls.append((path, strict, fresh))
            return [SimpleNamespace(id='file1', path='/Media/a.mkv', pickcode='pick1', size=123456789, is_directory=False)]

    monkeypatch.setattr('app.job_center.video_size_jobs.make_drive_client', lambda *args: Client())
    selection = ['Movie {tmdb-9}/a.strm']
    result = center.video_sizes.enqueue(root_id, selected_refs=selection)
    assert center.video_sizes.enqueue(root_id, selected_refs=selection)['jobId'] == result['jobId']
    execute(center, result['jobId'])
    report = center.video_sizes.view(root_id, result['jobId'])['report']
    assert report['scope'] == 'selected' and report['scope_complete'] and not report['complete']
    assert [entry['ref'] for entry in report['entries']] == selection
    assert calls == [('/Media', True, True)]
    assert not (report_path(result['jobId']).parent / 'active.json').exists()
    assert (root / selection[0]).read_bytes() == raw


@pytest.mark.parametrize('selection', [[], ['../a.strm'], ['/a.strm'], ['a.nfo'], ['a.strm', 'a.strm']])
def test_selected_diagnostic_rejects_unsafe_or_ambiguous_scope(setup, selection):
    center, _, root_id, _ = setup
    with pytest.raises(ValueError, match='size_selected_refs_invalid'):
        center.video_sizes.enqueue(root_id, selected_refs=selection)


def test_size_context_tolerates_reboot_device_drift_but_verifies_marker_and_inode(setup):
    from app.services.filesystem_catalog.binding import MARKER

    center, root, root_id, _ = setup
    with center.conn:
        center.conn.execute('UPDATE asset_root SET device=device+1 WHERE id=?', (root_id,))
    verified, drives = center.video_sizes.context(root_id, require_healthy=True)
    assert verified['id'] == root_id and 'drive1' in drives

    marker_path = root / MARKER
    saved_marker = marker_path.read_bytes()
    marker_path.unlink()
    with pytest.raises(CatalogStateError, match='size_root_unavailable_or_changed'):
        center.video_sizes.context(root_id, require_healthy=True)
    marker_path.write_bytes(saved_marker)

    with center.conn:
        center.conn.execute('UPDATE asset_root SET inode=inode+1 WHERE id=?', (root_id,))
    with pytest.raises(CatalogStateError, match='size_root_unavailable_or_changed'):
        center.video_sizes.context(root_id, require_healthy=True)

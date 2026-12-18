"""Cross-layer regressions for cleanup, configuration and media identities."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.subscription_commands import SubscriptionCommands
from app.application.player_access import PlayerAccess
from app.application.subscriptions import SubscriptionAlreadyExists
from app.config import AppConfig, AppPaths, CredentialStore
from app.contracts.moviepilot import parse_moviepilot_subscription
from app.contracts.subscriptions import SubscriptionCommand
from app.db import StrmOrphanRepo, SubscriptionRepo
from app.job_center import JobCenter, JobReadModel
from app.pipeline_store import iso, utcnow
from app.routes.discovery import create_router as discovery_router
from app.routes.moviepilot import create_router as player_router
from app.routes.subscriptions import create_router as subscriptions_router
from app.services import strm
from app.services.settings import SettingsApplicationService
from app.services.strm_orphans import delete_orphans
from app.services.strm_plan import build_plan
from app.security import SecurityManager
from current_pipeline import engine_for


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name, value in vars(AppPaths).copy().items():
        if isinstance(value, Path):
            monkeypatch.setattr(AppPaths, name, value)
    strm.reset_signing_key_cache()
    conn, engine = engine_for(tmp_path)
    yield conn, engine
    conn.close()
    strm.reset_signing_key_cache()


@pytest.mark.parametrize('cleanup', ['completed', 'failed', 'prune'])
def test_clearing_import_history_preserves_queued_work_and_retry_facts(project, cleanup):
    conn, engine = project
    center = JobCenter(conn, engine, SimpleNamespace())
    run = center.temp_import_run.start()['jobId']
    with conn:
        conn.execute('INSERT INTO temp_import_group(run_id,group_id,folder,metadata_json) VALUES(?,?,?,?)',
                     (run, 'group', '/incoming/movie', json.dumps({'selection': {'kind': 'movie', 'tmdbId': 901, 'title': 'Movie'}})))
        conn.execute('INSERT INTO temp_import_file(run_id,file_id,group_id,source_json,plan_json) VALUES(?,?,?,?,?)',
                     (run, 'file', 'group', '{}', json.dumps({'fileId': 'file', 'groupId': 'group'})))
    child = center.temp_import_run._enqueue_apply(run, ['group'], 'manual')['jobId']
    terminal = 'failed' if cleanup == 'failed' else 'succeeded'
    center.store.finish(run, terminal, 'scanner stopped')
    if cleanup == 'prune':
        with conn:
            conn.execute('UPDATE job_run SET completed_at=? WHERE id=?', (iso(utcnow() - timedelta(days=91)), run))
        assert center.store.prune(30) == 1
    else:
        result = getattr(center.store, 'clear_' + cleanup)()
        assert result['deletedJobs'] == 1
    model = JobReadModel(conn, center.store, tasks=engine.store, manual_pack_gaps=lambda identifier: engine.manual_pack_gaps(identifier))
    assert center.store.get(run)['history_hidden_at']
    assert center.store.get(child)['state'] == 'queued'
    assert not any(item['id'] == f'job:{run}' for item in model.list()['items'])
    assert model.notifications()['unread'] == 0
    loaded = center.temp_import_run.load_apply({'runId': run, 'groupIds': ['group']})
    assert loaded['groups'][0]['tmdbId'] == 901 and loaded['files'][0]['fileId'] == 'file'
    if cleanup == 'failed':
        assert center.store.retry(run)['history_hidden_at'] is None
        assert any(item['id'] == f'job:{run}' for item in model.list()['items'])
    else:
        assert center.store.clear_completed()['deletedJobs'] == 0


def test_failed_import_child_remains_retryable_after_clearing_failures(project):
    conn, engine = project
    center = JobCenter(conn, engine, SimpleNamespace())
    run = center.temp_import_run.start()['jobId']
    with conn:
        conn.execute('INSERT INTO temp_import_group(run_id,group_id,folder,metadata_json) VALUES(?,?,?,?)',
                     (run, 'group', '/incoming/movie', json.dumps({'selection': {'kind': 'movie', 'tmdbId': 901}})))
    child = center.temp_import_run._enqueue_apply(run, ['group'], 'manual')['jobId']
    center.store.finish(run, 'succeeded', 'scan done')
    center.store.finish(child, 'failed', 'retry later')
    center.store.clear_completed()
    center.store.clear_failed()
    retried = asyncio.run(center.temp_import_run.retry(run, 'group'))
    assert retried['jobId'] == child and retried['state'] == 'queued'
    assert center.store.get(child)['history_hidden_at'] is None


@pytest.mark.parametrize('change', ['unchanged', 'rewritten', 'replaced', 'symlink', 'legacy'])
def test_orphan_cleanup_requires_the_exact_previewed_file(project, change):
    conn, engine = project
    root = Path(engine.config.localMediaRoot)
    root.mkdir(exist_ok=True)
    target = root / 'orphan.strm'
    original = 'http://nas/redirect?path=%2Fa.mkv&pickcode=old'
    target.write_text(original)
    plan = build_plan([], target_root='/Media', local_root=root, base_url='http://nas:11580', drive_id='drive')
    repo = StrmOrphanRepo(conn)
    repo.replace_all('preview', plan.orphans)
    if change == 'rewritten':
        target.write_text('http://nas/redirect?path=%2Frestored.mkv&pickcode=new')
    elif change == 'replaced':
        new = root / 'new'
        new.write_text(original)
        new.replace(target)
    elif change == 'symlink':
        outside = root.parent / 'outside.strm'
        outside.write_text('must survive')
        target.unlink()
        target.symlink_to(outside)
    elif change == 'legacy':
        with conn:
            conn.execute('UPDATE strm_orphan SET fingerprint_json=NULL')
    result = delete_orphans(conn, engine.config, [str(target)])
    assert result['deleted'] == int(change == 'unchanged')
    if change == 'unchanged':
        assert not target.exists() and repo.fetch_all() == []
    else:
        assert target.exists() and result['rejected'] == [str(target)]


@pytest.mark.parametrize('legacy_device', [False, True])
def test_orphan_delete_tolerates_reboot_device_drift(project, legacy_device):
    conn, engine = project
    root = Path(engine.config.localMediaRoot)
    target = root / 'drift.strm'
    target.write_text('http://nas/redirect?path=%2Fdrift.mkv&pickcode=abc')
    plan = build_plan([], target_root='/Media', local_root=root, base_url='http://nas:11580', drive_id='drive')
    repo = StrmOrphanRepo(conn)
    repo.replace_all('preview', plan.orphans)
    stored = json.loads(repo.fetch_all()[0]['fingerprint_json'])
    assert 'device' not in stored
    if legacy_device:
        stored['device'] = target.stat().st_dev + 99
        with conn:
            conn.execute('UPDATE strm_orphan SET fingerprint_json=? WHERE path=?',
                         (json.dumps(stored, sort_keys=True), str(target)))
    with conn:
        conn.execute('UPDATE asset_root SET device=device+1')
    result = delete_orphans(conn, engine.config, [str(target)])
    assert result == {'deleted': 1, 'rejected': []}
    assert not target.exists() and repo.fetch_all() == []


def test_settings_patch_rebases_after_network_validation_and_preserves_credentials(project, monkeypatch):
    conn, engine = project
    runtime = SimpleNamespace(config=engine.config, db_conn=conn)
    runtime.reload_config = lambda: setattr(runtime, 'config', AppConfig.load())

    async def scenario():
        entered, resume = asyncio.Event(), asyncio.Event()
        async def ping(_client):
            entered.set()
            await resume.wait()
            return True
        monkeypatch.setattr('app.services.settings.TMDBClient.ping', ping)
        first = asyncio.create_task(SettingsApplicationService(runtime).update({'tmdbAPIKey': 'fixture-key'}))
        await entered.wait()
        await SettingsApplicationService(runtime).update({'jobRetentionDays': 90})
        CredentialStore.set('drive.updated-cookie', 'fixture-new-cookie')
        resume.set()
        await first
        assert runtime.config.jobRetentionDays == 90
        assert CredentialStore.get('drive.updated-cookie') == 'fixture-new-cookie'
        assert CredentialStore.get('tmdb.api_key') == 'fixture-key'
    asyncio.run(scenario())


@pytest.mark.parametrize('legacy', [False, True])
def test_native_and_player_movies_share_one_scope(project, legacy):
    conn, engine = project
    commands = SubscriptionCommands(conn)
    app = FastAPI()
    services = SimpleNamespace(subscription_application=lambda: commands,
                               db_conn=SimpleNamespace(connection=lambda: conn))
    app.include_router(subscriptions_router(services))
    security = SecurityManager()
    PlayerAccess(conn, security).configure(True, True)
    app.include_router(player_router(services, security))
    with TestClient(app) as client:
        result = client.post('/subscriptions', json={'title': 'Movie', 'tmdbId': 901, 'kind': 'movie', 'season': 1})
        assert result.status_code == 200 and result.json()['season'] is None
    if legacy:
        with conn:
            conn.execute("UPDATE subscription SET season=1 WHERE kind='movie'")
    player = parse_moviepilot_subscription({'media_source': 'themoviedb', 'media_id': '901', 'name': 'Movie', 'type': '电影'})
    with TestClient(app) as client:
        token = client.post('/api/v1/login/access-token', json={
            'username': 'automedia', 'password': 'correct-horse-battery-staple',
        }).json()['access_token']
        added = client.post('/api/v1/subscribe/', headers={'Authorization': 'Bearer ' + token}, json={
            'media_source': 'themoviedb', 'media_id': '901', 'name': 'Movie', 'type': '电影',
        })
        assert added.status_code == 200
    assert commands.add_player(player) == added.json()['data']['id']
    assert len(engine.subscription_repo.fetch_all()) == 1
    with pytest.raises(SubscriptionAlreadyExists):
        commands.create(SubscriptionCommand(title='Movie', tmdb_id=901, kind='movie'))
    commands.remove_player(901, None)
    assert commands.player_items() == []
    assert engine.subscription_repo.fetch_all() == []
    assert len(engine.subscription_repo.fetch_all(True)) == 1  # History survives the cancellation.


def test_restoring_archived_legacy_movie_normalizes_scope(project):
    conn, engine = project
    commands = SubscriptionCommands(conn)
    result = commands.create(SubscriptionCommand(title='Movie', tmdb_id=901, kind='movie'))
    commands.archive(result.subscription['id'])
    with conn:
        conn.execute('UPDATE subscription SET season=1')
    restored = commands.create(SubscriptionCommand(title='Movie', tmdb_id=901, kind='movie'))
    assert restored.restored and restored.subscription['id'] == result.subscription['id']
    assert conn.execute('SELECT season FROM subscription').fetchone()[0] is None


def test_discovery_distinguishes_movie_and_tv_ids(project):
    conn, engine = project
    SubscriptionRepo(conn).add({'id': 'tv', 'title': 'TV', 'tmdb_id': 901, 'kind': 'tv', 'season': 0})
    candidate = SimpleNamespace(id=901, to_dict=lambda: {'id': 901, 'title': 'Movie'})
    tmdb = SimpleNamespace(search_movie=AsyncMock(return_value=[candidate]), search_tv=AsyncMock(return_value=[candidate]),
                           media_details=AsyncMock(side_effect=lambda kind, identifier: {'id': identifier, 'mediaType': kind}))
    app = FastAPI()
    app.include_router(discovery_router(SimpleNamespace(tmdb_client=tmdb, db_subscription_repo=SubscriptionRepo(conn),
                                                        library=lambda: engine.snapshots)))
    with TestClient(app) as client:
        assert not client.get('/discovery/search?query=Movie&mediaType=movie').json()[0]['subscribed']
        assert client.get('/discovery/search?query=TV&mediaType=tv').json()[0]['subscriptionId'] == 'tv'
        from app.services.tmdb import TMDBSearchUnavailable
        tmdb.search_tv.side_effect = TMDBSearchUnavailable("api_key=private")
        failed = client.get('/discovery/search?query=TV&mediaType=tv')
        assert failed.status_code == 502
        assert "private" not in failed.text
        assert not client.get('/discovery/movie/901').json()['subscribed']
        assert client.get('/discovery/tv/901').json()['subscriptionId'] == 'tv'


def test_season_archive_discovery_and_create_only_preserve_original_scope(project):
    """Same title/ID in a different kind, season or unrelated work must never restore the wrong row."""
    conn, engine = project
    cmd = SubscriptionCommands(conn)
    def add(kind, season=None, tmdb=901, **kw):
        return cmd.create(SubscriptionCommand(title='同名作品', tmdb_id=tmdb, kind=kind, season=season, **kw)).subscription['id']

    first = add('tv', 1)
    archived = add('tv', 2, start_episode=4, quality='HDR')
    cmd.archive(archived)
    movie = add('movie')
    cmd.archive(movie)
    other = add('tv', 2, tmdb=902)
    cmd.archive(other)
    tmdb = SimpleNamespace(media_details=AsyncMock(side_effect=lambda kind, id: {
        'id': id, 'title': '同名作品',
        # Catalog no longer reports S2: the archived local scope must still be reachable.
        'seasons': [{'season': 1, 'episodeCount': 6}, {'season': 3, 'episodeCount': 8}],
    }))
    services = SimpleNamespace(tmdb_client=tmdb, db_subscription_repo=SubscriptionRepo(conn),
                               subscription_application=lambda: cmd, library=lambda: engine.snapshots)
    app = FastAPI()
    app.include_router(discovery_router(services))
    app.include_router(subscriptions_router(services))
    with TestClient(app) as client:
        d = client.get('/discovery/tv/901').json()
        scopes = {s['season']: s for s in d['seasons']}
        assert scopes[1]['subscriptionId'] == first and scopes[2]['archivedSubscriptionId'] == archived
        assert not scopes[2]['subscriptionId'] and not scopes[3]['archivedSubscriptionId'] and not d['archivedSubscriptionId']
        assert client.get('/discovery/movie/901').json()['archivedSubscriptionId'] == movie
        before = conn.execute('SELECT COUNT(*) FROM job_run').fetchone()[0]
        new = {'kind': 'tv', 'tmdbId': 901, 'season': 2, 'title': '另一份草稿', 'startEpisode': 1}
        assert client.post('/subscriptions/create-only', json=new).status_code == 409
        assert conn.execute('SELECT COUNT(*) FROM job_run').fetchone()[0] == before
        old = services.db_subscription_repo.get(archived)
        assert old['archived_at'] and old['start_episode'] == 4 and old['quality'] == 'HDR'
        assert client.post('/subscriptions/'+archived+'/restore').status_code == 200
        kept = services.db_subscription_repo.get(archived)
        assert not kept['archived_at'] and kept['start_episode'] == 4 and kept['quality'] == 'HDR'
        assert services.db_subscription_repo.get(movie)['archived_at'] and services.db_subscription_repo.get(other)['archived_at']
        result = client.post('/subscriptions/create-only', json={**new, 'season': 3})
        assert result.status_code == 200 and result.json()['id'] not in (first, archived) and not result.json()['restored']
        assert client.post('/subscriptions/create-only', json={**new, 'season': 3}).status_code == 409


def test_new_season_form_cannot_overlap_concurrently_created_whole_series(project):
    conn, _ = project
    commands = SubscriptionCommands(conn)
    whole = commands.create(SubscriptionCommand(title='Series', tmdb_id=333, kind='tv')).subscription['id']
    with pytest.raises(SubscriptionAlreadyExists, match='整剧'):
        commands.create(SubscriptionCommand(title='Series', tmdb_id=333, kind='tv', season=2), create_only=True)
    assert [s['id'] for s in SubscriptionRepo(conn).fetch_all(True)] == [whole]
    commands.create(SubscriptionCommand(title='Second', tmdb_id=444, kind='tv', season=2), create_only=True)
    with pytest.raises(SubscriptionAlreadyExists, match='范围重叠'):
        commands.create(SubscriptionCommand(title='Second', tmdb_id=444, kind='tv'), create_only=True)

"""Production readers reject unsafe inventories and never borrow Emby presence."""

import asyncio
import hashlib
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.application.asset_inventory import register_root, scan_root
from app.application.delivery_reservation import DeliveryReservationService
from app.application.inventory_reconciliation import adopt_local_assets, missing_plan, subscription_counts
from app.config import AppPaths
from app.contracts.delivery_reservation import ReservationRequest
from app.domain import resource_share_hash
from app.services.filesystem_catalog.binding import MARKER
from app.services.library_inventory import InventoryUnavailable
from app.services.strm import build_strm_url
from app.pipeline_store import iso, utcnow
from current_pipeline import engine_for, movie_subscription


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path, configured=False)
    key = tmp_path / 'strm-sign.key'
    key.write_bytes(b'local-inventory-signing-key-32-bytes')
    monkeypatch.setattr(AppPaths, 'STRM_KEY', key)
    root = Path(engine.config.localMediaRoot)
    root.mkdir()
    movie = root / '电影' / '测试 (2026) {tmdb-901}'
    movie.mkdir(parents=True)
    target = movie / 'movie.strm'
    target.write_text(build_strm_url('http://nas:11580', '/Media/a.mkv', 'pick', 'drive', key=key.read_bytes()))
    nfo = movie / 'movie.nfo'
    nfo.write_text('<movie><tmdbid>901</tmdbid><title>本地电影</title><year>2026</year><plot>本地简介</plot><thumb>https://image.tmdb.org/t/p/w342/abc.jpg</thumb></movie>')
    show = root / '剧集' / '测试剧 {tmdb-202}'
    season = show / 'Season 0'
    season.mkdir(parents=True)
    (show / 'tvshow.nfo').write_text('<tvshow><tmdbid>202</tmdbid><title>本地剧集</title></tvshow>')
    episode = season / 'S00E01.strm'
    episode.write_bytes(target.read_bytes())
    episode.with_suffix('.nfo').write_text('<episodedetails><season>0</season><episode>1</episode><title>特别篇</title></episodedetails>')
    registered = register_root(conn, root, initialize_marker=True, mount_confirmed=True)
    assert scan_root(conn, registered['id'], signing_key=key.read_bytes())['status'] == 'published'
    engine.config.inventory = {'source':'filesystem','rootId':registered['id'],'bindingVersion':1}
    engine.drive_repo.add({"id":"drive", "name":"115", "kind":"pan115", "configs":{"cookie":"fixture-cookie"}})
    engine.config.assetDelivery = {"enabled":True,"scope":"all","rootId":registered["id"],"driveId":"drive"}
    library = engine.snapshots.local_reader()
    conn.commit()
    yield conn, engine, library, target, nfo
    conn.close()


def test_local_presence_metadata_and_paging_never_read_emby(inventory):
    conn, engine, library, target, nfo = inventory
    statements = []
    conn.set_trace_callback(statements.append)
    page = library.media_page(limit=1)
    assert page['total'] == 2 and page['nextCursor']
    next_page = library.media_page(limit=1, cursor=page['nextCursor'])
    assert next_page['items'][0]['id'] != page['items'][0]['id']
    movie = library.media_by_tmdb(901, 'movie')
    assert movie['title'] == '本地电影' and movie['overview'] == '本地简介'
    assert movie['production_year'] == 2026 and movie['poster_url'].startswith('https://image.tmdb.org/')
    assert library.media_by_tmdb(999) is None
    assert library.present_episodes(202) == {(0, 1)}
    assert library.episodes_for_item(library.media_by_tmdb(202)) [0]['title'] == '特别篇'
    assert not any('emby_' in sql.lower() for sql in statements)
    assert not any('local_mutation_intent' in sql.lower() for sql in statements)
    assert not conn.in_transaction


def test_empty_kind_matches_omitted_filter_in_real_library_http(inventory):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.library import create_router

    _, _, library, _, _ = inventory
    application = FastAPI()
    application.include_router(create_router(SimpleNamespace(library=lambda:library)),prefix='/api/v1')
    with TestClient(application) as client:
        all_media=client.get('/api/v1/library').json()
        empty=client.get('/api/v1/library?query=&kind=&libraryId=&status=&limit=50')
        assert empty.status_code==200
        assert empty.json()==all_media and all_media['total']==2
        assert {item['kind'] for item in all_media['items']}=={'movie','tv'}
        first=client.get('/api/v1/library?kind=&limit=1').json()
        second=client.get('/api/v1/library',params={'kind':'','limit':1,'cursor':first['nextCursor']}).json()
        assert first['total']==second['total']==2 and first['items']+second['items']==all_media['items']
        for kind in ['movie','tv']:
            page=client.get('/api/v1/library',params={'kind':kind}).json()
            assert page['total']==1 and page['items'][0]['kind']==kind


@pytest.mark.parametrize('fault', ['stale','unavailable','conflict','mass_disappearance','unbound','wrong_path','missing_candidate'])
def test_unknown_inventory_never_becomes_empty_presence(inventory, fault):
    conn, engine, library, target, nfo = inventory
    with conn:
        if fault == 'stale':
            conn.execute('UPDATE asset_scan SET finished_at=? WHERE status=\'published\'', (iso(utcnow()-timedelta(hours=1)),))
        elif fault in {'unavailable','mass_disappearance'}:
            conn.execute('UPDATE asset_root SET health=?', ('unavailable' if fault=='unavailable' else 'needs_review',))
        elif fault == 'conflict':
            conn.execute("INSERT INTO asset_scan_issue SELECT published_scan_id,99,'movie.strm','identity_conflict' FROM asset_root")
        elif fault == 'missing_candidate':
            conn.execute("UPDATE media_asset SET state='missing_candidate' WHERE path LIKE '电影/%'")
        elif fault == 'unbound':
            (Path(engine.config.localMediaRoot)/MARKER).unlink()
        else:
            engine.config.localMediaRoot += '-other'
    with pytest.raises(InventoryUnavailable):
        engine.snapshots.media_by_tmdb(901, 'movie')
    before = conn.execute('SELECT COUNT(*) FROM pipeline_task').fetchone()[0]
    with pytest.raises(InventoryUnavailable):
        asyncio.run(engine.reconcile_subscription(movie_subscription()))
    assert conn.execute('SELECT COUNT(*) FROM pipeline_task').fetchone()[0] == before


def test_display_metadata_refresh_preserves_asset_and_size_version(inventory):
    conn, engine, library, target, nfo = inventory
    before = library.verified_files('movie', 901)[0]
    assert next(item for item in library.media_page()['items'] if item['tmdb_id']==901)['title'] == '本地电影'
    nfo.write_text(nfo.read_text().replace('本地电影', '更新后的标题'))
    scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())
    after = library.verified_files('movie', 901)[0]
    assert (before['id'],before['version_id'],before['sha256']) == (after['id'],after['version_id'],after['sha256'])
    assert library.media_by_tmdb(901)['title'] == '更新后的标题'
    assert next(item for item in library.media_page()['items'] if item['tmdb_id']==901)['title'] == '更新后的标题'


def test_local_subscription_http_reuses_batch_poster_and_hides_internal_fields(inventory):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.subscriptions import create_router
    from app.application.subscription_queries import SubscriptionQueries

    conn, engine, library, target, nfo = inventory
    engine.subscription_repo.add(movie_subscription('without-poster'))
    services = SimpleNamespace(subscription_queries=lambda:SubscriptionQueries(conn,lambda:engine.config))
    application = FastAPI()
    application.include_router(create_router(services))
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        with TestClient(application) as client:
            response = client.get('/subscriptions')
        assert response.status_code == 200
        item = next(item for item in response.json() if item['id']=='without-poster')
        assert item['posterURL'] == 'https://image.tmdb.org/t/p/w342/abc.jpg'
        assert item['posterPath'] is None
        assert 'inventoryPosterUrl' not in item and 'inventoryPosterURL' not in item
        assert len([sql for sql in statements if 'asset_scan_observation' in sql]) <= 2
        assert not any('local_mutation_intent' in sql.lower() for sql in statements)
    finally:
        conn.set_trace_callback(None)


def test_media_page_rechecks_mount_after_reading_snapshot(inventory, monkeypatch):
    conn, engine, library, target, nfo = inventory
    original = library._enrich_media
    def read_then_unmount(*args):
        result = original(*args)
        (Path(engine.config.localMediaRoot)/MARKER).unlink()
        return result
    monkeypatch.setattr(library, '_enrich_media', read_then_unmount)
    with pytest.raises(InventoryUnavailable):
        library.media_page()


def test_decoded_cache_does_not_hide_missing_asset_version(inventory):
    conn, engine, library, target, nfo = inventory
    assert library.media_page()['total'] == 2
    with conn:
        conn.execute('UPDATE media_asset SET current_version_id=NULL')
    with pytest.raises(InventoryUnavailable):
        library.media_page()


def test_media_page_rejects_generation_that_expires_during_request(inventory, monkeypatch):
    conn, engine, library, target, nfo = inventory
    monkeypatch.setattr('app.services.library_inventory.utcnow', lambda:utcnow()+timedelta(hours=1))
    with pytest.raises(InventoryUnavailable):
        library.media_page()


def test_adoption_records_proof_and_never_marks_external_work_completed(inventory):
    conn, engine, library, target, nfo = inventory
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription)
    engine.config.inventory = {'source':'filesystem','rootId':library.root_id,'bindingVersion':1}
    assert adopt_local_assets(conn, engine.store, library, subscription) == 1
    assert engine.store.get_task(task['id'])['state'] == 'adopted'
    proof = dict(conn.execute('SELECT * FROM local_adoption_receipt').fetchone())
    assert proof['sha256'] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert proof['asset_id'] and proof['asset_version_id'] and proof['scan_id']
    assert adopt_local_assets(conn, engine.store, library, subscription) == 0
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 0


def test_changed_file_cannot_be_adopted_from_old_scan(inventory):
    conn, engine, library, target, nfo = inventory
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription)
    target.write_text('changed')
    with pytest.raises(InventoryUnavailable, match='本地库存'):
        adopt_local_assets(conn, engine.store, library, subscription)
    assert engine.store.get_task(task['id'])['state'] == 'pending_search'
    assert conn.execute('SELECT COUNT(*) FROM local_adoption_receipt').fetchone()[0] == 0


@pytest.mark.parametrize("work", ["search", "reserved", "submitted"])
def test_reconcile_settled_subscription_closes_only_unsubmitted_work(inventory, work):
    conn, engine, library, _, _ = inventory
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription)
    if work != "search":
        engine.store.set_fields(task["id"], state="pending_transfer")
        url = "https://115.com/s/reconcile-local"
        service = DeliveryReservationService(conn)
        claim = service.reserve(ReservationRequest(
            task["id"], library.root_id, library.binding_version, "drive", "movie", 901,
            None, None, resource_share_hash(url),
        ))
        if work == "submitted":
            transfer = engine.store.find_or_create_transfer(task["id"], url, "drive", "/incoming")
            service.bind_transfer(claim.reservation.id, task["id"], transfer["id"])
            service.authorize_submit(claim.reservation.id, task["id"], "fixture", lease_until=utcnow() + timedelta(minutes=1))

    result = asyncio.run(engine.reconcile_subscription(subscription))

    assert result["settled"] and result["created"] == 0
    assert engine.store.get_task(task["id"])["state"] == {
        "search": "adopted", "reserved": "cancelled", "submitted": "transferring",
    }[work]


def test_missing_movie_reconciliation_reads_one_inventory_snapshot(inventory):
    conn, engine, _, _, _ = inventory
    subscription = {**movie_subscription(), "tmdb_id": 654}
    engine.subscription_repo.add(subscription)
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert asyncio.run(engine.reconcile_subscription(subscription))["created"] == 1
    finally:
        conn.set_trace_callback(None)
    assert sum("COUNT(*) AS count FROM media_asset" in sql for sql in statements) == 1
    assert sum("WITH issue_paths AS MATERIALIZED" in sql for sql in statements) == 1


def test_missing_plan_keeps_s00_separate_and_is_read_only(inventory):
    conn, engine, library, target, nfo = inventory
    library.replace_tmdb_episodes(202, [{'season':0,'episode':1,'aired':True,'air_date':'2000-01-01'}, {'season':1,'episode':1,'aired':True,'air_date':'2000-01-01'}])
    subscription = {'id':'preview','tmdb_id':202,'kind':'tv','season':0,'start_episode':1}
    before = conn.total_changes
    assert missing_plan(conn, library, subscription)['missing'] == []
    subscription['season'] = 1
    assert missing_plan(conn, library, subscription)['missing'] == [(1,1)]
    assert conn.total_changes == before


def test_subscription_counts_batch_preserves_media_namespaces_and_episode_scopes(inventory):
    conn, engine, library, target, nfo = inventory
    library.replace_tmdb_episodes(202, [
        {'season':0,'episode':1,'aired':True,'air_date':'2000-01-01'}, {'season':0,'episode':2,'aired':True,'air_date':'2000-01-01'},
        {'season':1,'episode':1,'aired':True,'air_date':'2000-01-01'}, {'season':1,'episode':2,'aired':True,'air_date':'2000-01-01'},
    ])
    subscriptions = [
        {'id':'movie','kind':'movie','tmdb_id':901,'season':None},
        {'id':'movie-same-id-as-tv','kind':'movie','tmdb_id':202,'season':None},
        {'id':'tv','kind':'tv','tmdb_id':202,'season':None},
        {'id':'special','kind':'tv','tmdb_id':202,'season':0},
        {'id':'season','kind':'tv','tmdb_id':202,'season':1,'start_episode':2},
        {'id':'old-only','kind':'movie','tmdb_id':999,'season':None},
    ]
    before = conn.total_changes
    result = {row['id']:row for row in subscription_counts(conn, library, subscriptions)}
    assert result['movie']['movie_present'] == 1
    assert result['movie-same-id-as-tv']['movie_present'] == 0
    assert result['old-only']['movie_present'] == 0
    assert (result['tv']['expected_count'],result['tv']['missing_count']) == (2,2)
    assert (result['special']['expected_count'],result['special']['missing_count']) == (2,1)
    assert (result['season']['expected_count'],result['season']['missing_count']) == (1,1)
    assert all(row['inventory_scan_id'] and row['inventory_source']=='filesystem' for row in result.values())
    assert conn.total_changes == before and not conn.in_transaction


def test_subscription_counts_catalogue_reads_do_not_grow_with_subscriptions(inventory):
    conn, engine, library, target, nfo = inventory
    subscriptions = [{'id':str(index),'kind':'tv','tmdb_id':202,'season':None} for index in range(32)]
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert len(subscription_counts(conn, library, subscriptions)) == len(subscriptions)
    finally:
        conn.set_trace_callback(None)
    catalog_reads = [sql for sql in statements if 'asset_scan_observation' in sql.lower()]
    assert len(catalog_reads) <= 2, 'subscription list repeatedly parses the whole asset catalogue'


def test_subscription_counts_never_reuses_presence_after_mount_disappears(inventory):
    conn, engine, library, target, nfo = inventory
    subscriptions = [{'id':'movie','kind':'movie','tmdb_id':901,'season':None}]
    assert subscription_counts(conn, library, subscriptions)[0]['movie_present'] == 1
    (Path(engine.config.localMediaRoot)/MARKER).unlink()
    summary = subscription_counts(conn, library, subscriptions)[0]
    assert summary["inventory_state"] == "unavailable"
    assert summary["missing_count"] is None and summary["progress_status"] is None


def test_media_grouping_keeps_all_episodes_and_deduplicates_versions(inventory):
    conn, engine, library, target, nfo = inventory
    season = Path(engine.config.localMediaRoot) / '剧集' / '测试剧 {tmdb-202}' / 'Season 1'
    season.mkdir()
    for name, episode in (('S01E01',1), ('S01E01.4K',1), ('S01E02',2)):
        (season/(name+'.strm')).write_bytes(target.read_bytes())
        (season/(name+'.nfo')).write_text(
            f'<episodedetails><season>1</season><episode>{episode}</episode></episodedetails>')
    assert scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())['status'] == 'published'
    engine.subscription_repo.add({**movie_subscription('tv-sub'), 'kind':'tv', 'tmdb_id':202, 'season':1})
    library.replace_tmdb_episodes(202, [
        {'season':0,'episode':1,'aired':True,'air_date':'2000-01-01'},
        *[{'season':1,'episode':episode,'aired':True,'air_date':'2000-01-01'} for episode in range(1,4)],
    ])
    page = library.media_page(kind='tv')
    assert page['total'] == 1
    item = page['items'][0]
    assert item['presentEpisodeCount'] == 3
    assert item['expectedEpisodeCount'] == 3 and item['missingEpisodeCount'] == 1
    assert library.present_episodes(202) == {(0,1),(1,1),(1,2)}
    assert len(library.verified_files('tv',202)) == 4


def test_media_page_query_work_stays_bounded_for_many_distinct_works(inventory):
    conn, engine, library, target, nfo = inventory
    root = Path(engine.config.localMediaRoot)
    for index in range(128):
        movie = root / '电影' / f'电影 {index} {{tmdb-{10000+index}}}'
        movie.mkdir()
        (movie/'movie.strm').write_bytes(target.read_bytes())
        (movie/'movie.nfo').write_text(f'<movie><tmdbid>{10000+index}</tmdbid><title>电影 {index}</title></movie>')
    assert scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())['status'] == 'published'
    steps = 0

    def bounded_query():
        nonlocal steps
        steps += 1000
        return int(steps > 2_000_000)

    conn.set_progress_handler(bounded_query, 1000)
    try:
        assert library.media_page(limit=50)['total'] == 130
    finally:
        conn.set_progress_handler(None, 0)




def test_historical_task_cannot_execute_or_retry(inventory):
    conn, engine, _, _, _ = inventory
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription)
    task = engine.store.set_fields(task["id"], completion_policy="legacy_emby")
    engine._search = AsyncMock(side_effect=AssertionError("no external work"))
    asyncio.run(engine.process(task))
    engine._search.assert_not_awaited()
    with pytest.raises(ValueError, match="历史任务"):
        engine.retry_task(task["id"])
    assert engine.store.acquire_next() is None




def test_mutation_invalidates_scans_started_on_either_side_of_write(inventory):
    from app.services.local_media import LocalMediaWrites
    from app.services.filesystem_catalog.store import CatalogStore
    from app.services.filesystem_catalog.scanner import FilesystemScanner
    from app.application.asset_inventory import catalog_transaction
    conn, engine, library, target, _ = inventory
    store = CatalogStore(conn)
    writes = LocalMediaWrites(conn, engine.config)
    observed = FilesystemScanner(Path(engine.config.localMediaRoot), signing_key=AppPaths.STRM_KEY.read_bytes()).scan()
    with catalog_transaction(conn):
        old_scan = store.begin(library.root_id)
        store.stage(old_scan, observed)
    from app.services.filesystem_catalog.reader import RootReader
    import json
    payload = (target.read_text() + '\n').encode()
    intent = writes.coordinator.prepare(target, 'write', payload=payload)
    try:
        assert not conn.in_transaction
        with catalog_transaction(conn):
            assert not store.publish(old_scan)
            racing_scan = store.begin(library.root_id)
            store.stage(racing_scan, observed)
        with RootReader(Path(writes.root['path'])) as reader:
            reader.write_bytes(intent['path'], payload, json.loads(intent['before_json']))
    finally:
        writes.coordinator.settle(intent)
        writes.coordinator.release(intent['id'])
    with catalog_transaction(conn):
        assert not store.publish(racing_scan)
    assert store.scan(racing_scan)['reason'] == 'local_change_during_scan'
    with pytest.raises(InventoryUnavailable):
        library.media()
    assert scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())['status'] == 'published'
    assert library.media_by_tmdb(901)


def test_failed_mutation_remains_unknown_and_bad_binding_prevents_disk_write(inventory, monkeypatch):
    from app.services.local_media import LocalMediaWrites
    from app.services.filesystem_catalog.reader import CatalogReadError
    conn, engine, library, target, _ = inventory
    writes = LocalMediaWrites(conn, engine.config)
    from app.services.filesystem_catalog.reader import RootReader
    with monkeypatch.context() as patch:
        def fail_write(*_args, **_kwargs):
            raise OSError('write failed')
        patch.setattr(RootReader, 'write_bytes', fail_write)
        with pytest.raises(OSError):
            writes.write_text(target, 'will fail')
    with pytest.raises(InventoryUnavailable):
        library.media()
    before = target.read_bytes()
    (Path(engine.config.localMediaRoot)/MARKER).unlink()
    with pytest.raises(CatalogReadError):
        writes.write_text(target, 'must not write')
    assert target.read_bytes() == before and not conn.in_transaction


@pytest.mark.parametrize("failure", ["delete", "transition"])
def test_cleanup_invalidates_inventory_even_when_completion_fails(inventory, monkeypatch, failure):
    from app.services.local_media import LocalMediaWrites
    conn, engine, library, target, nfo = inventory
    cloud_path = "/Media/" + str(target.relative_to(engine.config.localMediaRoot).with_suffix(".mkv"))
    if failure == "delete":
        from app.services.filesystem_catalog.reader import RootReader
        original_unlink = RootReader.unlink_unchanged
        def fail_nfo(reader, ref, expected):
            if ref.endswith('.nfo'):
                raise OSError("delete failed")
            return original_unlink(reader, ref, expected)
        monkeypatch.setattr(RootReader, "unlink_unchanged", fail_nfo)
    with pytest.raises(OSError, match="failed"):
        writes = LocalMediaWrites(conn, engine.config)
        writes.remove_replaced(engine.config.localMediaRoot, "/Media", [cloud_path])
        raise OSError("transition failed")
    assert not target.exists()
    assert nfo.exists() == (failure == "delete")
    with pytest.raises(InventoryUnavailable):
        library.media_by_tmdb(901,"movie")
    assert not conn.in_transaction


def test_orphan_cleanup_invalidates_published_presence(inventory):
    from app.db import StrmOrphanRepo
    from app.services.strm_plan import build_plan
    from app.services.strm_orphans import delete_orphans

    conn, engine, library, target, _ = inventory
    preview = build_plan([], target_root='/Media', local_root=Path(engine.config.localMediaRoot),
                         base_url=engine.config.redirectBaseURL, drive_id='drive')
    StrmOrphanRepo(conn).replace_all('preview', preview.orphans)
    assert delete_orphans(conn, engine.config, [str(target)])['deleted'] == 1
    assert not target.exists()
    with pytest.raises(InventoryUnavailable):
        library.media_by_tmdb(901)




def test_local_artwork_is_bounded_and_never_reads_symlink_target(inventory, tmp_path):
    from app.services.filesystem_catalog.artwork import local_artwork
    from app.services.filesystem_catalog.reader import CatalogReadError
    conn, engine, library, target, _ = inventory
    identifier = library.verified_files('movie', 901)[0]['id']
    image = target.parent/'poster.jpg'
    payload = b'\xff\xd8\xffimage'
    image.write_bytes(payload)
    assert local_artwork(conn, identifier, engine.config.localMediaRoot) == (payload, 'image/jpeg')
    image.unlink()
    outside = tmp_path/'outside.jpg'
    outside.write_bytes(payload + b'private')
    image.symlink_to(outside)
    with pytest.raises(CatalogReadError, match='artwork_missing'):
        local_artwork(conn, identifier, engine.config.localMediaRoot)
    image.unlink()
    image.write_bytes(b'x' * (20*1024*1024+1))
    with pytest.raises(CatalogReadError, match='file_too_large'):
        local_artwork(conn, identifier, engine.config.localMediaRoot)


def test_local_restart_checks_directory_before_clearing_history_and_never_syncs_emby(inventory):
    from app.job_center import JobCenter
    from types import SimpleNamespace
    conn, engine, library, _, _ = inventory
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription)
    engine.config.inventory = {'source':'filesystem','rootId':library.root_id,'bindingVersion':1}
    center = JobCenter(conn, engine, SimpleNamespace())
    result = center.enqueue_subscription_restart(subscription['id'])
    job = center.store.get(result['jobId'])
    handler = center.subscriptions_jobs
    handler.reconcile_subscription = AsyncMock()
    handler.run_prewarm = AsyncMock()
    with conn:
        conn.execute("UPDATE asset_root SET health='unavailable'")
    with pytest.raises(InventoryUnavailable):
        asyncio.run(handler.restart_subscription(job))
    assert engine.store.get_task(task['id'])['state'] == 'pending_search'
    with conn:
        conn.execute("UPDATE asset_root SET health='healthy'")
    engine.store.cancel(task['id'])
    asyncio.run(handler.restart_subscription(job))
    handler.reconcile_subscription.assert_awaited_once()


def test_business_root_facts_match_diagnostics_without_reading_mutation_journal(inventory):
    from app.services.filesystem_catalog.query import CatalogQuery

    conn, engine, library, target, nfo = inventory
    query = CatalogQuery(conn)
    detailed = query.root(library.root_id)
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        state = query.root(library.root_id, include_local_changes=False)
        assert state == {key: value for key, value in detailed.items() if key != 'localChanges'}
        assert library.facts()['scanId'] == state['published_scan_id']
        assert not any('local_mutation_intent' in sql.lower() for sql in statements)
    finally:
        conn.set_trace_callback(None)


def test_root_detail_and_overview_keep_complete_live_local_changes(inventory):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.assets import create_router
    from test_local_changes_projection import add_intent

    conn, engine, library, target, nfo = inventory
    add_intent(conn, 1, root=library.root_id, state='prepared')
    add_intent(conn, 2, root=library.root_id, state='conflict', error='file_changed')
    conn.commit()
    application = FastAPI()
    application.include_router(create_router(SimpleNamespace(
        config=engine.config, db_conn=SimpleNamespace(connection=lambda: conn),
    )))
    with TestClient(application) as client:
        detail = client.get(f'/api/v1/assets/roots/{library.root_id}')
        assert detail.status_code == 200
        expected = {'pendingCount': 1, 'recentConflicts': [{
            'id': '000002', 'relativePath': '目录/2.strm', 'operation': 'delete',
            'errorCode': 'file_changed', 'updatedAt': '2026-10-21T00:00:00+00:00',
        }]}
        assert detail.json()['localChanges'] == expected
        overview = client.get('/api/v1/assets/overview')
        assert overview.status_code == 200
        assert overview.json()['roots'][0]['localChanges'] == expected
        with conn:
            conn.execute("UPDATE local_mutation_intent SET state='no_change' WHERE state='prepared'")
        refreshed = client.get(f'/api/v1/assets/roots/{library.root_id}')
        assert refreshed.json()['localChanges'] == {**expected, 'pendingCount': 0}


def test_overview_native_json_preserves_canonical_nulls_defaults_and_extra_fields(inventory):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api_utils import to_camel
    from app.contracts.api_responses import InventoryOverview
    from app.routes.assets import create_router
    from app.services.filesystem_catalog.query import CatalogQuery
    from app.job_center.store import JobStore
    conn,engine,_library,_target,_nfo=inventory
    JobStore(conn).enqueue(module='system',kind='asset_inventory_scan',title='扫描',source='manual',target_type='asset_root',target_id=None)
    query=CatalogQuery(conn)
    with query.snapshot():
        raw={'configured_path':str(Path(engine.config.localMediaRoot).absolute()),'roots':query.roots(),
             'active_jobs':[dict(row) for row in conn.execute("SELECT id,kind,state,target_id FROM job_run WHERE kind IN ('asset_root_register','asset_inventory_scan') AND state IN ('queued','running','waiting_retry') ORDER BY created_at")],
             'recent_jobs':[dict(row) for row in conn.execute("SELECT id,kind,state,target_id,failure_code FROM job_run WHERE kind IN ('asset_root_register','asset_inventory_scan') ORDER BY created_at DESC LIMIT 20")],
             'mode':'filesystem','automation_enabled':True,'inventory_source':'filesystem',
             'video_size_maintenance_available':False}
    expected=InventoryOverview.model_validate(to_camel(raw)).model_dump(mode='json',by_alias=True,exclude_unset=True)
    application=FastAPI()
    application.include_router(create_router(SimpleNamespace(config=engine.config,db_conn=SimpleNamespace(connection=lambda:conn))))
    with TestClient(application) as client:
        response=client.get('/api/v1/assets/overview')
    assert response.status_code==200 and response.json()==expected
    assert response.json()['recentJobs'][0]['failureCode'] is None
    assert response.json()['activeJobs'][0]['targetId'] is None


@pytest.mark.parametrize('payload', [[], None, {}, {'title': 12, 'id': 'x'}, {'title': 'a', 'id': []}, {'title': 'a', 'id': 'x', 'extra': True}])
def test_library_rejects_malformed_cursor_with_400(inventory, payload):
    import base64
    import json
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.library import create_router
    _, _, library, _, _ = inventory
    app = FastAPI(); app.include_router(create_router(SimpleNamespace(library=lambda: library)))
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
    with TestClient(app) as client:
        assert client.get('/library', params={'cursor': cursor}).status_code == 400


def test_default_library_page_hydrates_only_the_requested_page(inventory, monkeypatch):
    _, _, library, _, _ = inventory
    original = library._enrich_media
    projected = []
    def enrich(items, files):
        projected.append(len(items))
        return original(items, files)
    monkeypatch.setattr(library, '_enrich_media', enrich)
    page = library.media_page(limit=1)
    assert page['total'] == 2 and page['nextCursor']
    assert projected == [2]  # one visible row plus a continuation sentinel
    second = library.media_page(limit=1, cursor=page['nextCursor'])
    assert len(second['items']) == 1 and projected[-1] == 1


def test_library_async_read_owns_connection_and_leaves_event_loop_responsive(inventory, monkeypatch):
    import threading
    from app.services.library_inventory import FilesystemLibrary
    conn, _, library, _, _ = inventory
    main_thread = threading.get_ident()
    entered, released = threading.Event(), threading.Event()
    original = FilesystemLibrary.media_page
    def read(self, **filters):
        assert self.conn is not conn and threading.get_ident() != main_thread
        entered.set()
        assert released.wait(3)
        return original(self, **filters)
    monkeypatch.setattr(FilesystemLibrary, 'media_page', read)
    async def verify():
        task = asyncio.create_task(library.media_page_async(limit=1))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await asyncio.sleep(0)  # runs while the read owner is intentionally blocked
            assert not task.done()
        finally:
            released.set()
        assert (await task)['total'] == 2
    asyncio.run(verify())


def test_retired_size_maintenance_cannot_schedule_or_queue_work(inventory):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.assets import create_router

    conn, engine, library, _, _ = inventory
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(
        config=engine.config, db_conn=SimpleNamespace(connection=lambda: conn),
    )))
    route = f"/api/v1/assets/roots/{library.root_id}/video-size-maintenance"
    with TestClient(app) as client:
        assert client.get("/api/v1/assets/overview").json()["videoSizeMaintenanceAvailable"] is False
        assert client.put(route, json={"enabled": True, "autoPublish": True}).status_code == 410
        assert client.post(route + "/run", json={"renewAll": True}).status_code == 410
    assert conn.execute("SELECT count(*) FROM job_run WHERE kind='strm_video_size_maintain'").fetchone()[0] == 0

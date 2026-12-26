"""Legacy files keep their evidence while confirmed episode coordinates converge."""

import asyncio
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.asset_inventory import scan_root
from app.application.inventory_reconciliation import adopt_local_assets, missing_plan, subscription_counts
from app.application.pipeline_delivery_context import frozen_episode_output
from app.application.subscription_queries import SubscriptionQueries
from app.config import AppPaths
from app.contracts.episode_identity import EpisodeIdentityError
from app.episode_store import EpisodeCache
from app.job_center import JobCenter
from app.job_center.constants import _JobDeferred
from app.job_center.episode_identity_jobs import EpisodeIdentityJobs, EpisodeIdentityJobDependencies
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.pipeline_store import iso, utcnow
from app.services.episode_identity.inventory_backfill import backfill_inventory_page
from app.services.filesystem_catalog.library import AssetLibraryQuery
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.library_inventory import InventoryUnavailable
from app.services.strm import build_strm_url
from job_fixtures import pipeline_double
from test_episode_identity_context import bound as bound
from test_episode_task_creation import enable
from test_pipeline_delivery_context import delivery as delivery


def _file(engine, tmdb, season, episode, variant=''):
    show = Path(engine.config.localMediaRoot) / '动漫' / f'沧元图 {{tmdb-{tmdb}}}'
    directory = show / f'Season {season}'
    directory.mkdir(parents=True, exist_ok=True)
    (show / 'tvshow.nfo').write_text(f'<tvshow><tmdbid>{tmdb}</tmdbid><title>沧元图</title></tvshow>')
    target = directory / f'沧元图.S{season:02d}E{episode:02d}{variant}.strm'
    target.write_text(build_strm_url('http://nas:11580', '/Media/test.mkv', f'pick-{tmdb}{variant}', 'drive-a',
                                    key=AppPaths.STRM_KEY.read_bytes()))
    return target


def _scan(conn, library):
    result = scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())
    assert result['status'] == 'published'
    return result['id']


def test_primary_inventory_deduplicates_content_and_preserves_old_filters_and_versions(bound, monkeypatch):
    conn, engine, _, alias, _ = enable(bound,monkeypatch)
    main_file = _file(engine,229192,1,54)
    alias_file = _file(engine,987654,2,1)
    library = engine.snapshots.local_reader()
    scan = _scan(conn, library)
    with pytest.raises(InventoryUnavailable) as unavailable:
        library.present_episodes(987654)
    assert unavailable.value.code == 'identity_inventory_backfill_pending'
    assert backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None).recorded == 2

    EpisodeCache(conn).replace_tmdb_episodes(987654,[{'season':2,'episode':n,'air_date':'2000-01-01'} for n in (1,2)])
    page = library.media_page(kind='tv',limit=1)
    assert page['total'] == 1 and page['nextCursor'] is None
    item = page['items'][0]
    assert item['tmdb_id'] == 229192 and item['presentEpisodeCount'] == 1
    assert item['expectedEpisodeCount'] == 1 and item['missingEpisodeCount'] == 0
    assert library.present_episodes(229192) == {(1,54)}
    assert library.present_episodes(987654) == {(2,1)}
    assert library.media_item(f'asset:{library.root_id}:tv:987654')['id'] == item['id']
    assert [(row['season'],row['episode']) for row in library.episodes_for_item(item)] == [(1,54)]
    assert missing_plan(conn,library,alias)['missing'] == [(2,2)]
    assert subscription_counts(conn,library,[alias])[0]['missing_count'] == 1
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.library import create_router
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(library=lambda:library,db_subscription_repo=engine.subscription_repo,
        api_pipeline=engine)))
    with TestClient(app) as client:
        detail = client.get(f'/library/asset:{library.root_id}:tv:987654').json()
    assert detail['tmdbId'] == 229192 and detail['expectedEpisodeCount'] == 1 and detail['missingEpisodeCount'] == 0
    assert [(row['season'],row['episode'],row['status']) for row in detail['episodes']] == [(1,54,'completed')]

    catalog = AssetLibraryQuery(conn)
    grouped = catalog.media_page(library.root_id,tmdb_id=987654)['items']
    assert [(row['tmdb_id'],row['file_count'],row['episode_count']) for row in grouped] == [(229192,2,1)]
    assert catalog.episodes(library.root_id,987654)['items'] == [
        {'season':2,'episode':1,'file_count':2,'status':'indexed'},
    ]
    files = catalog.files(library.root_id,'tv',987654)['items']
    assert len({row['version_id'] for row in files}) == 2
    assert all((row['tmdb_id'],row['season'],row['episode']) == (987654,2,1) for row in files)
    assert catalog.stats(library.root_id)['additional_version_count'] == 1
    assert main_file.exists() and alias_file.exists()
    assert conn.execute('SELECT count(*) FROM asset_delivery_receipt').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM local_adoption_receipt').fetchone()[0] == 0


def test_withdrawn_mapping_changes_current_projection_without_rewriting_scan_evidence(bound, monkeypatch):
    conn, engine, _, _, _ = enable(bound,monkeypatch)
    _file(engine,987654,2,1)
    library = engine.snapshots.local_reader()
    scan = _scan(conn,library)
    backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None)
    old = tuple(conn.execute('SELECT * FROM episode_inventory_asset').fetchone())
    assert library.present_episodes(229192) == {(1,54)}
    with conn:
        conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")
    assert library.present_episodes(229192) == set()
    assert library.present_episodes(987654) == {(2,1)}
    assert library.media()[0]['tmdb_id'] == 987654
    assert tuple(conn.execute('SELECT * FROM episode_inventory_asset').fetchone()) == old
    newer = _scan(conn,library)
    assert backfill_inventory_page(conn,library.root_id,newer,checkpoint=lambda:None).recorded == 0
    assert tuple(conn.execute('SELECT * FROM episode_inventory_asset').fetchone()) == old


def test_read_views_distinguish_current_numbering_from_frozen_task_and_file_evidence(bound, monkeypatch):
    conn, engine, old, subscription, _ = enable(bound, monkeypatch)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?", (old["id"],))
    task, created = engine.store.create_task(subscription, 2, 1)
    assert created
    with conn:
        conn.execute("UPDATE pipeline_task SET state='completed' WHERE id=?", (task["id"],))
    output = {"tmdbId": 229192, "season": 1, "episode": 54}
    EpisodeCache(conn).replace_tmdb_episodes(987654, [
        {"season": 2, "episode": episode, "air_date": "2000-01-01"} for episode in (1, 2)
    ])
    asset = _file(engine, 987654, 2, 1)
    library = engine.snapshots.local_reader()
    scan = _scan(conn, library)
    catalog = CatalogQuery(conn)
    before_backfill, = catalog.assets(library.root_id)["items"]
    assert "episode_output" not in before_backfill
    backfill_inventory_page(conn, library.root_id, scan, checkpoint=lambda: None)

    subscriptions = SubscriptionQueries(conn, lambda: engine.config)
    jobs = JobReadModel(conn, JobStore(conn))

    def episodes():
        return subscriptions.detail(subscription["id"], jobs=jobs, prewarm_state=lambda *_: {},
                                    refresh_state=lambda _: {})["episodes"]

    def history():
        return {item["id"]: item for item in subscriptions.history(subscription["id"], 0, 10)["items"]}

    tracked, unmapped = episodes()
    assert (tracked["season"], tracked["episode"], tracked["episodeOutput"]) == (2, 1, output)
    assert "episodeOutput" not in unmapped
    indexed, = catalog.assets(library.root_id)["items"]
    assert indexed["episode_output"] == {"tmdb_id": 229192, "season": 1, "episode": 54}
    assert indexed["observation"]["identity"] == {"kind": "tv", "tmdb_id": 987654, "season": 2, "episode": 1}
    versions = catalog.versions(indexed["id"])
    original_bytes = asset.read_bytes()

    with conn:
        conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")

    assert all("episodeOutput" not in episode for episode in episodes())
    current, = catalog.assets(library.root_id)["items"]
    assert "episode_output" not in current
    assert current["observation"] == indexed["observation"]
    assert catalog.versions(indexed["id"]) == versions
    assert asset.read_bytes() == original_bytes
    job = jobs.detail(f"media:{task['id']}")
    assert (job["season"], job["episode"], job["episodeOutput"]) == (2, 1, output)
    historical = history()
    assert historical[task["id"]]["episodeOutput"] == output
    assert historical[old["id"]]["episodeOutput"] == output
    assert frozen_episode_output({**old, "delivery_context_json": bound[3].serialize()}) is None
    assert frozen_episode_output({**old, "delivery_context_json": "broken"}) is None
    assert engine.store.get_task(task["id"])["delivery_context_json"] == task["delivery_context_json"]


def test_backfill_is_resumable_and_never_publishes_a_stale_or_cancelled_page(bound, monkeypatch):
    from app.services.episode_identity import inventory_backfill
    conn, engine, _, _, _ = enable(bound,monkeypatch)
    _file(engine,229192,1,54)
    _file(engine,987654,2,1)
    library = engine.snapshots.local_reader()
    scan = _scan(conn,library)
    monkeypatch.setattr(inventory_backfill,'PAGE_SIZE',1)

    def stop():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        backfill_inventory_page(conn,library.root_id,scan,checkpoint=stop)
    assert conn.execute('SELECT count(*) FROM episode_inventory_asset').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM episode_inventory_backfill').fetchone()[0] == 0

    jobs = JobStore(conn)
    worker = EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,None))
    identifier, = worker.enqueue_inventory_due(utcnow())
    assert worker.enqueue_inventory_due(utcnow()) == []
    with pytest.raises(_JobDeferred):
        asyncio.run(worker.project_inventory(jobs.get(identifier)))
    assert json.loads(jobs.get(identifier)['metadata_json'])['scanId'] == scan
    assert conn.execute('SELECT completed_at FROM episode_inventory_backfill').fetchone()[0] is None
    asyncio.run(worker.project_inventory(jobs.get(identifier)))
    assert conn.execute('SELECT completed_at FROM episode_inventory_backfill').fetchone()[0] is not None
    assert conn.execute('SELECT count(*) FROM episode_inventory_asset').fetchone()[0] == 2

    _scan(conn,library)
    with pytest.raises(EpisodeIdentityError,match='identity_inventory_scan_changed'):
        backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None)
    with pytest.raises(InventoryUnavailable):
        library.present_episodes(229192)


def test_reconcile_waits_across_backfill_retries_and_uses_the_current_scan(bound, monkeypatch):
    conn, engine, old, alias, _ = enable(bound, monkeypatch)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?", (old["id"],))
    _file(engine, 229192, 1, 54)
    library = engine.snapshots.local_reader()
    old_scan = _scan(conn, library)
    cache = EpisodeCache(conn)
    episodes = [{"season": 2, "episode": 1, "air_date": "2000-01-01"}]
    cache.replace_tmdb_episodes(987654, episodes)
    cache.record_subscription_schedule(987654, {2: 1}, 2, "Ended")
    cache.record_series_status(987654, "Ended")
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={2: 1}, last_aired_season=2, status="Ended", first_air_date=None, poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=episodes),
    )
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    job_id = center.enqueue_reconcile(alias["id"], "scheduled")["jobId"]

    for _ in range(6):
        asyncio.run(center._worker_step("system"))
        job = center.store.get(job_id)
        assert (job["state"], job["failure_code"]) == ("waiting_retry", "identity_inventory_backfill_pending")
        with conn:
            conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    assert [task["id"] for task in engine.store.list_tasks(subscription_id=alias["id"])] == [old["id"]]

    current_scan = _scan(conn, library)
    with pytest.raises(EpisodeIdentityError, match="identity_inventory_scan_changed"):
        backfill_inventory_page(conn, library.root_id, old_scan, checkpoint=lambda: None)
    backfill_inventory_page(conn, library.root_id, current_scan, checkpoint=lambda: None)

    adopt = engine.reconciliation._adopt
    latest_scan = None

    async def publish_during_adoption(reader, subscription, snapshot):
        nonlocal latest_scan
        count = await adopt(reader, subscription, snapshot)
        if latest_scan is None:
            latest_scan = _scan(conn, library)
        return count

    monkeypatch.setattr(engine.reconciliation, "_adopt", publish_during_adoption)
    asyncio.run(center._worker_step("system"))
    job = center.store.get(job_id)
    assert (job["state"], job["failure_code"]) == ("waiting_retry", "inventory_not_current")
    assert latest_scan and latest_scan != current_scan
    backfill_inventory_page(conn, library.root_id, latest_scan, checkpoint=lambda: None)
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    assert library.present_episodes(987654) == {(2, 1)}
    assert [task["id"] for task in engine.store.list_tasks(subscription_id=alias["id"])] == [old["id"]]
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0


@pytest.mark.parametrize('case', ['reuse','quality','leased','two_versions','replace','changed_mapping'])
def test_untouched_alias_task_reuses_only_one_verified_current_version(bound, monkeypatch, case):
    conn, engine, old, alias, _ = enable(bound,monkeypatch)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?", (old['id'],))
    task, _ = engine.store.create_task(alias,2,1)
    library = engine.snapshots.local_reader()
    path = _file(engine,229192,1,54)
    if case == 'two_versions':
        _file(engine,229192,1,54,'.1080p')
    scan = _scan(conn,library)
    backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None)
    original = path.read_bytes()
    if case == 'replace':
        path.write_bytes(original+b'changed')
    if case == 'quality':
        with conn:conn.execute("UPDATE subscription SET quality='BluRay' WHERE id=?", (alias['id'],))
    if case == 'leased':
        engine.store.set_fields(task['id'],lease_until=iso(utcnow()+timedelta(minutes=2)))
    if case == 'changed_mapping':
        adopt = engine.store.adopt_local_asset
        def change(proof):
            with conn:conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")
            return adopt(proof)
        monkeypatch.setattr(engine.store,'adopt_local_asset',change)

    if case in ('replace','changed_mapping'):
        with pytest.raises(ValueError):
            adopt_local_assets(conn,engine.store,library,alias)
    else:
        assert adopt_local_assets(conn,engine.store,library,alias) == int(case=='reuse')
    receipt = conn.execute('SELECT * FROM local_adoption_receipt WHERE task_id=?', (task['id'],)).fetchone()
    evidence = conn.execute('SELECT * FROM episode_inventory_reuse WHERE task_id=?', (task['id'],)).fetchone()
    if case == 'reuse':
        assert receipt['scan_id'] == scan and receipt['sha256'] == hashlib.sha256(original).hexdigest()
        assert evidence['episode_id'] == bound[-2] and evidence['asset_version_id'] == receipt['asset_version_id']
        assert engine.store.get_task(task['id'])['state'] == 'adopted'
        assert path.read_bytes() == original
    else:
        assert receipt is None and evidence is None
        assert engine.store.get_task(task['id'])['state'] == 'pending_search'
    assert conn.execute('SELECT count(*) FROM asset_delivery_receipt').fetchone()[0] == 0


def test_previous_subscription_summary_rejects_changed_aliases_and_incomplete_numbering(bound, monkeypatch):
    from app.application.asset_inventory import catalog_transaction
    from app.services.filesystem_catalog.store import CatalogStore

    conn, engine, _, _, _ = enable(bound, monkeypatch)
    _file(engine, 987654, 2, 1)
    _file(engine, 229192, 1, 53)
    library = engine.snapshots.local_reader()
    first = _scan(conn, library)
    backfill_inventory_page(conn, library.root_id, first, checkpoint=lambda: None)
    alias_url = f"asset:{library.root_id}:tv:987654"
    current = library.media_item(alias_url)
    assert library.present_episodes(current["tmdb_id"]) == {(1, 53), (1, 54)}
    with catalog_transaction(conn):
        CatalogStore(conn).begin(library.root_id)
    keys = {("tv", 229192), ("tv", 987654)}
    _, _, present, _ = library.previous_subscription_presence(keys)
    assert present[("tv", 229192)] == {(1, 53), (1, 54)} and present[("tv", 987654)] == {(2, 1)}
    blocked = InventoryUnavailable("inventory_not_current", reason="scan_in_progress", root_id=library.root_id)
    pending = library.pending_media_display(alias_url, blocked)
    assert pending["inventoryState"] == "previous" and pending["previousPresentCount"] == 2
    assert (pending["id"], pending["title"]) == (current["id"], current["title"])
    assert library.pending_media_display(f"asset:{library.root_id}:tv:785432", blocked) is None
    with conn:
        conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")
    with pytest.raises(InventoryUnavailable) as changed:
        library.previous_subscription_presence(keys)
    assert changed.value.reason == "identity_backfill_pending"
    with conn:
        conn.execute("UPDATE episode_inventory_backfill SET completed_at=NULL WHERE root_id=?", (library.root_id,))
    with pytest.raises(InventoryUnavailable) as blocked:
        library.previous_subscription_presence(keys)
    assert blocked.value.reason == "identity_backfill_pending"


@pytest.mark.parametrize("canonical_only_episode", [False, True])
def test_postpublish_display_is_previous_until_actual_backfill_then_recovers(bound, monkeypatch, canonical_only_episode):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import library as media_api, subscriptions as sub_api

    conn, engine, _, sub, _ = enable(bound, monkeypatch)
    _file(engine, 987654, 2, 1)
    if canonical_only_episode:
        _file(engine, 229192, 1, 53)
    library = engine.snapshots.local_reader()
    EpisodeCache(conn).replace_tmdb_episodes(987654, [
        {"season": 2, "episode": n, "air_date": "2000-01-01"} for n in range(1, 7)
    ])
    first = _scan(conn, library)
    backfill_inventory_page(conn, library.root_id, first, checkpoint=lambda: None)
    queries = SubscriptionQueries(conn, lambda: engine.config)
    jobs = JobReadModel(conn, JobStore(conn))
    api = FastAPI()
    services = SimpleNamespace(subscription_queries=lambda: queries, library=lambda: library,
        db_subscription_repo=engine.subscription_repo, api_pipeline=engine, subscription_detail=lambda id:
        queries.detail(id, jobs=jobs, prewarm_state=lambda *_: {}, refresh_state=lambda *_: {}))
    api.include_router(sub_api.create_router(services)); api.include_router(media_api.create_router(services))
    item = f"/library/asset:{library.root_id}:tv:987654"
    canonical = f"/library/asset:{library.root_id}:tv:229192"
    absent = f"/library/asset:{library.root_id}:tv:785432"
    expected_count = 2 if canonical_only_episode else 1

    def summaries(client, state):
        card = next(x for x in client.get("/subscriptions").json() if x["id"] == sub["id"])
        details = client.get(f"/subscriptions/{sub['id']}").json()
        for row in [card, details]:
            assert (row["inventoryState"], row["presentCount"], row["expectedCount"], row["missingCount"]) == (state, 1, 6, 5)
        return card, details

    with TestClient(api) as client:
        summaries(client, "current")
        current = client.get(item).json()
        assert current["presentEpisodeCount"] == expected_count
        assert current["id"] == canonical.removeprefix("/library/")
        assert client.get(canonical).json()["presentEpisodeCount"] == expected_count
        assert client.get(absent).status_code == 404
        second = _scan(conn, library)
        assert first != second
        card, details = summaries(client, "previous")
        assert card["inventoryScanId"] == first
        assert details["inventoryBlock"]["lastCompleteAt"] == conn.execute(
            "SELECT finished_at FROM asset_scan WHERE id=?", (first,)).fetchone()[0]
        assert details["inventoryBlock"]["reason"] == "identity_backfill_pending"
        assert [e["previousInventoryState"] for e in details["episodes"]] == ["present"] + ["missing"] * 5
        assert all(e["inventoryState"] == "unknown" and "deliveryReceipt" not in e for e in details["episodes"])
        pending = client.get(item).json()
        assert pending["id"] == current["id"] and pending["title"] == current["title"]
        assert pending["previousPresentCount"] == expected_count
        assert pending["inventoryState"] == "previous" and "presentEpisodeCount" not in pending and "episodes" not in pending
        assert client.get(canonical).json()["previousPresentCount"] == expected_count
        assert client.get(absent).status_code == 404
        for guard in [lambda: missing_plan(conn, library, sub), lambda: adopt_local_assets(conn, engine.store, library, sub)]:
            with pytest.raises(InventoryUnavailable, match="编号"):
                guard()
        # Previous display evidence is not a wash target or a means to
        # turn pending identity into write permission.
        from app.application.manual_wash import workspace
        from app.contracts.manual_wash import WashWorkspaceRequest
        wash = workspace(conn, WashWorkspaceRequest(kind="tv",tmdbId=229192,scope="season",season=1,goal="1080p_sdr_hevc"),
                         engine.config.inventory, engine.config.localMediaRoot)
        assert wash.plan.unavailableReason == "inventory_unavailable"
        assert not wash.sources and not wash.plan.episodeKeys and not wash.canExecute
        # Simulate resumable, incomplete work (the completed predecessor head
        # no longer exists). The separate display certificate must survive.
        with conn:
            conn.execute("UPDATE episode_inventory_backfill SET scan_id=?,completed_at=NULL", (second,))
        summaries(client, "previous")
        assert backfill_inventory_page(conn, library.root_id, second, checkpoint=lambda: None).recorded == 0
        summaries(client, "current")
        recovered = client.get(item).json()
        assert (recovered["id"], recovered["title"], recovered["presentEpisodeCount"]) == (
            current["id"], current["title"], expected_count)
        assert client.get(absent).status_code == 404
        assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["physical", "version", "alias", "root_version", "cold", "extra_generation", "identity_revision", "zero_authority", "asset_scan_id", "absent_head"])
def test_postpublish_change_or_absent_proof_denies_previous_display(bound, monkeypatch, change):
    conn, engine, _, sub, _ = enable(bound, monkeypatch)
    path = _file(engine, 987654, 2, 1)
    library = engine.snapshots.local_reader()
    first = _scan(conn, library)
    if change != "cold":
        backfill_inventory_page(conn, library.root_id, first, checkpoint=lambda: None)
    if change == "physical":
        # A metadata-only change keeps the STRM version and path count identical.
        nfo = path.parents[1] / "tvshow.nfo"
        nfo.write_text(nfo.read_text().replace("沧元图", "新标题"))
    second = _scan(conn, library)
    if change == "extra_generation":
        _scan(conn, library)
    with conn:
        if change == "version":
            conn.execute("UPDATE media_asset SET current_version_id=NULL")
        elif change == "alias":
            conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")
        elif change == "root_version":
            conn.execute("UPDATE asset_root SET change_seq=change_seq+1")
        elif change == "identity_revision":
            conn.execute("UPDATE episode_series SET revision=revision+1")
        elif change == "asset_scan_id":
            conn.execute("UPDATE media_asset SET last_seen_scan_id=?", (first,))
        elif change == "absent_head":
            conn.execute("DELETE FROM episode_inventory_backfill")
        elif change == "zero_authority":
            conn.execute("DELETE FROM inventory_display_evidence")
    blocked = InventoryUnavailable("identity_inventory_backfill_pending", root_id=library.root_id)
    pending = library.pending_media_display(f"asset:{library.root_id}:tv:987654", blocked)
    assert pending["inventoryState"] == "unavailable"
    assert pending["title"] == "剧集详情" and "previousPresentCount" not in pending
    unknown = library.pending_media_display(f"asset:{library.root_id}:tv:785432", blocked)
    assert unknown["inventoryState"] == "unavailable" and "previousPresentCount" not in unknown
    with pytest.raises(InventoryUnavailable):
        library.previous_subscription_presence({("tv", 987654)})
    assert first != second and conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0


def test_transfer_facts_nas_proof_revalidates_selected_binding_and_generation(bound, monkeypatch):
    from app.application.transfer_evidence import episode_facts
    conn,engine,old,subscription,_ = enable(bound, monkeypatch)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?", (old["id"],))
    task, created = engine.store.create_task(subscription, 2, 1)
    assert created
    library = engine.snapshots.local_reader()
    def facts():
        with library.catalog.snapshot():
            return episode_facts(conn,task["id"],root_id=library.root_id,
                                 binding_version=library.binding_version,local_path=library.configured_path)
    # The new task and metadata alone cannot establish delivery.
    _file(engine,987654,2,2)
    scan=_scan(conn,library)
    backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None)
    assert facts()["inventory"]=="missing"
    _file(engine,987654,2,1)
    scan=_scan(conn,library)
    backfill_inventory_page(conn,library.root_id,scan,checkpoint=lambda:None)
    result=facts()
    assert (result["inventory"],result["scope"],result["fileIdentity"])==("present","no_linked_request","unknown")
    assert result["inventoryCheckedAt"]
    with library.catalog.snapshot():
        assert episode_facts(conn,task["id"],root_id=library.root_id,binding_version=999,local_path=library.configured_path)["inventory"] == "unverified"

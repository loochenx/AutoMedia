import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts.external_sources import ExternalSourceCreate
from app.job_center import JobCenter
from app.pipeline_store import utcnow
from app.services.episode_gap_query import gap_page
from app.services.external_sources import save_source
from app.services.external_feed import FeedClient, _xml, ExternalSourceError
from current_pipeline import engine_for
from test_resource_gaps import series


@pytest.fixture
def setup(tmp_path):
    conn, engine = engine_for(tmp_path)
    try:
        tv = series(engine)
        task, _ = engine.store.create_task(tv, 1, 1)
        asyncio.run(engine._search(task))
        yield conn, engine, JobCenter(conn, engine, SimpleNamespace()), task
    finally:
        conn.close()


def test_discovery_round_and_replay(setup, monkeypatch):
    conn, engine, center, task = setup
    def page():
        return gap_page(conn, engine.snapshots, limit=30, offset=0, group="all")
    assert page()["searchable"] == 1
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    engine.config.resourcePrewarmScope = "disabled"
    center.gap_jobs.enqueue_due(utcnow())
    assert not conn.execute("SELECT 1 FROM job_run WHERE kind='episode_gap_search'").fetchone()
    engine.config.resourcePrewarmScope = "missing"
    for _ in range(2):
        center.gap_jobs.enqueue_due(utcnow())
    job = center.store.acquire()
    assert job["kind"] == "episode_gap_search"
    asyncio.run(center._execute(job))
    center.store.finish(job["id"], "succeeded", "完成")
    center.gap_jobs.enqueue_due(utcnow())
    assert not center.store.acquire()
    gap = page()["items"][0]
    assert gap["group"] == "unavailable" and gap["nextSearchAt"]
    from app.pipeline_store.resource_waits import resource_waits
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore
    read = JobReadModel(conn, JobStore(conn), tasks=engine.store)
    wait = read.detail("media:" + task["id"])["resourceWait"]
    assert wait["nextSearchAt"] == gap["nextSearchAt"]
    assert resource_waits(conn, [dict(conn.execute("SELECT * FROM pipeline_task WHERE id=?", (task["id"],)).fetchone())])[task["id"]] == wait
    engine.config.resourcePrewarmScope = "disabled"
    assert page()["items"][0]["nextSearchAt"] is None
    paused = JobReadModel(conn, JobStore(conn), tasks=engine.store, automatic_search=lambda: False)
    assert not paused.detail("media:" + task["id"])["resourceWait"].get("nextSearchAt")
    engine.config.resourcePrewarmScope = "missing"
    assert gap["searches"][0]["source"] == "PanSou"
    center.enqueue_gap_search([task["id"]], True)
    asyncio.run(center._execute(center.store.acquire()))
    assert search.await_count == 1
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


@pytest.mark.parametrize("kind", ["rss", "torznab"])
def test_source_discovery_and_duplicate_links(setup, monkeypatch, kind):
    conn, engine, center, task = setup
    engine.config.pansouAPIAddress = None
    src = save_source(conn, ExternalSourceCreate(name="来源", kind=kind, url="https://example.org/feed?secret=1234", token="PRIVATE"))
    assert src["address"] == "https://example.org"
    # The public generated UUID can legitimately contain these four digits.
    # Check all actual source fields (including extra fields) for credential leakage.
    public_fields = {key: value for key, value in src.items() if key != "id"}
    assert "PRIVATE" not in str(public_fields) and "1234" not in str(public_fields)
    async def get(self, params, validators=None):
        if params.get("t") == "caps":
            return _xml(b'<caps><searching><search available="yes" supportedParams="q"/></searching></caps>'), httpx.Headers()
        return _xml("""<rss><channel><item><title>测试剧 S01E01 1080p</title>
        <link>https://115.com/s/gap001</link></item></channel></rss>""".encode()), httpx.Headers()
    monkeypatch.setattr(FeedClient, "_get", get)
    if kind == "rss":
        center.gap_jobs.enqueue_due(utcnow())
    else:
        center.enqueue_gap_search([task["id"]], False)
    job = center.store.acquire()
    asyncio.run(center._execute(job))
    assert conn.execute("SELECT count(*) FROM external_source_item").fetchone()[0] == 1
    assert engine.store.get_task(task["id"])["state"] == "pending_search"
    asyncio.run(center._execute(job))
    assert conn.execute("SELECT count(*) FROM resource_origin").fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_xml_rejects_doctype():
    with pytest.raises(ExternalSourceError):
        _xml(b'<!DOCTYPE feed [<!ENTITY a "secret">]><feed>&a;</feed>')


def test_throttle_is_not_a_negative_search(setup, monkeypatch):
    from app.services.pansou import PansouSearchError
    conn, engine, center, task = setup
    search = AsyncMock(side_effect=PansouSearchError("rate limited", 429, 3600))
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    for deep in (True, False):
        center.enqueue_gap_search([task["id"]], deep)
        asyncio.run(center._worker_step(None))
    assert search.await_count == 1
    assert search.await_args.kwargs["refresh"] is True
    page = gap_page(conn, engine.snapshots, limit=30, offset=0, group="all")
    assert page["counts"]["waiting"] == 1
    assert page["counts"]["unavailable"] == 0
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_atom_conditional_request_and_secret_rotation(setup, monkeypatch):
    from app.contracts.external_sources import ExternalSourceUpdate
    from app.services.external_sources import fetch_source, delete_source, list_sources
    conn, engine, center, task = setup
    source = save_source(conn, ExternalSourceCreate(name="更新", kind="rss", url="https://example.org/feed", token="secret"))
    calls = []

    async def get(self, params, validators=None):
        calls.append((self.source.token, validators))
        if validators:
            return None
        return _xml(b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Series S01E01</title>'
                    b'<link href="https://115.com/s/demo"/></entry></feed>'), httpx.Headers({"ETag": "abc"})

    monkeypatch.setattr(FeedClient, "_get", get)
    sid = source["id"]
    assert asyncio.run(fetch_source(conn, sid)) == 1
    assert asyncio.run(fetch_source(conn, sid)) == 0
    assert calls[-1] == ("secret", {"If-None-Match": "abc"})
    save_source(conn, ExternalSourceUpdate(url="https://other.example/feed"), sid)
    asyncio.run(fetch_source(conn, sid))
    assert calls[-1][0] is None and not calls[-1][1]
    delete_source(conn, sid)
    assert not list_sources(conn)
    assert conn.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1


def test_gap_routes_reject_stale_selection_and_redact_invalid_source(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import episode_gaps, external_sources

    conn, engine, center, task = setup
    services = SimpleNamespace(db_conn=SimpleNamespace(connection=lambda: conn),
                               library=lambda: engine.snapshots, api_jobs=center, api_pipeline=engine)
    api = FastAPI()
    for route in (episode_gaps, external_sources):
        api.include_router(route.create_router(services))
    with TestClient(api) as client:
        assert client.get("/subscriptions/gaps").json()["total"] == 1
        subscription = task["subscription_id"]
        query = {"subscriptionId": subscription, "season": 1, "episode": 1}
        scoped = client.get("/subscriptions/gaps", params=query).json()
        assert scoped["scope"] == query
        assert scoped["total"] == 1 and scoped["items"][0]["taskId"] == task["id"]
        for change in ({"subscriptionId": "unknown"}, {"season": 2}, {"episode": 2}):
            excluded = client.get("/subscriptions/gaps", params={**query, **change}).json()
            assert excluded["total"] == 0 and excluded["items"] == []
        assert client.get("/subscriptions/gaps", params={"season": 1}).status_code == 422
        assert client.get("/subscriptions/gaps", params={"subscriptionId": subscription, "episode": 1}).status_code == 422
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds": ["gone"]}).status_code == 409
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds": [task["id"]]}).json()["jobId"]
        result = client.post("/api/v1/external-sources", json={"url": "https://example.com/?token=private"})
        assert result.status_code == 422 and "private" not in result.text


@pytest.mark.parametrize(("reason", "delay"), [
    ("scan_in_progress", 30), ("identity_backfill_pending", 30), ("binding_unavailable", 900),
])
def test_inventory_block_releases_job_without_claiming_a_search(setup, monkeypatch, reason, delay):
    from app.pipeline_store import parse_iso
    from app.services.library_inventory import InventoryUnavailable

    conn, engine, center, task = setup
    discover = AsyncMock(return_value=[])
    monkeypatch.setattr(type(center.gap_jobs), "discover", discover)
    center.gap_jobs.enqueue_due()
    job = center.store.acquire()
    start = utcnow()
    with monkeypatch.context() as blocked:
        def unavailable():
            raise InventoryUnavailable("inventory_not_current", reason=reason)
        blocked.setattr(engine.snapshots, "local_reader", unavailable)
        assert gap_page(conn, engine.snapshots, limit=30, offset=0, group="all")["inventoryBlocked"] == 1
        asyncio.run(center._execute(job))
    paused = center.store.get(job["id"])
    assert paused["state"] == "waiting_retry" and not paused["lease_until"]
    assert delay <= (parse_iso(paused["next_run_at"]) - start).total_seconds() <= delay + 5
    discover.assert_not_awaited()
    assert not conn.execute("SELECT 1 FROM episode_gap_plan").fetchone()
    assert not conn.execute("SELECT 1 FROM episode_gap_search").fetchone()
    center.gap_jobs.enqueue_due()
    assert not center.store.acquire()
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=NULL WHERE id=?", (job["id"],))
    resumed = center.store.acquire()
    assert resumed["id"] == job["id"]
    asyncio.run(center._execute(resumed))
    discover.assert_awaited_once()
    assert discover.await_args.args[2]["id"] == task["id"]


def test_only_complete_rounds_advance_the_retry_schedule(setup, monkeypatch):
    from datetime import timedelta
    from app.pipeline_store import iso, parse_iso
    from app.services import episode_gaps as gaps

    conn, _, _, task = setup
    now = utcnow()
    monkeypatch.setattr(gaps, "utcnow", lambda: now)
    def check(facts, attempts, delay):
        gaps.save_round(conn, gaps.searchable_tasks(conn), facts)
        plan = conn.execute("SELECT * FROM episode_gap_plan WHERE task_id=?", (task["id"],)).fetchone()
        assert plan["attempts"] == attempts
        assert parse_iso(plan["next_search_at"]) == now + delay

    check([], 0, timedelta(hours=2))
    done = gaps.Evidence("PanSou", "测试剧", "全剧", 0, "已检索")
    for _ in range(3):
        page = gaps.Evidence("Telegram", "测试剧", "近 90 天", 0, "等待继续检索", False,
                             iso(now + timedelta(seconds=2)))
        check([done, page], 0, timedelta(minutes=5))
        now += timedelta(minutes=5)
    check([done], 1, timedelta(hours=2))
    now += timedelta(hours=2)
    check([done], 2, timedelta(hours=6))
    now += timedelta(hours=6)
    check([done], 3, timedelta(days=1))
    now += timedelta(days=30)
    check([done], 4, timedelta(days=7))


@pytest.mark.parametrize("filter_name", ["keyword", "q", "Query", "search"])
def test_feed_title_filter_is_public_but_credentials_remain_private(filter_name):
    from app.contracts.external_sources import ExternalSourceTest
    from app.services.external_feed import _feed

    source = ExternalSourceTest(kind="rss", token="PRIVATE",
                                url=f"https://example.org/?{filter_name}=Example&x=FIRST&x=SECOND")
    titles = ["Example S01E01", "Example PRIVATE", "FIRST", "SECOND"]
    items = "".join(f"<item><title>{title}</title><link>https://115.com/s/link{i}</link></item>"
                    for i, title in enumerate(titles))
    feed = _feed(_xml(f"<rss><channel>{items}</channel></rss>".encode()),
                 httpx.Headers({"etag": "SECOND"}), source)
    assert [entry.title for entry in feed.entries.values()] == [titles[0]]
    assert feed.unsupported == 3 and feed.etag is None


@pytest.mark.parametrize("first", ["rss", "telegram"])
def test_cross_provider_download_identity_preserves_original_and_origins(setup, monkeypatch, first):
    import base64
    from app.domain import resource_share_hash
    from app.services.external_sources import fetch_source

    conn, engine, _, _ = setup
    digest = "ab" * 20
    base32 = base64.b32encode(bytes.fromhex(digest)).decode()
    link = "magnet:?xt=urn:btih:" + digest
    original = link + "&dn=Series.S01E01.mkv&tr=https://example.org/announce"
    async def get(self, params, validators=None):
        return _xml(f"<rss><channel><item><title>Series S01E01</title><link>{link}</link>"
                    "</item></channel></rss>".encode()), httpx.Headers()

    monkeypatch.setattr(FeedClient, "_get", get)
    src = save_source(conn, ExternalSourceCreate(name="来源", kind="rss", url="https://example.org/rss"))
    if first == "telegram":
        engine.resources.ingest("telegram", "Series S01E01", original)
    assert asyncio.run(fetch_source(conn, src["id"])) == 1
    if first == "rss":
        engine.resources.ingest("telegram", "Series S01E01", original)
    rid, _ = engine.resources.ingest("pansou", "Series S01E01", "magnet:?xt=urn:btih:" + base32)
    assert asyncio.run(fetch_source(conn, src["id"])) == 0
    item, = conn.execute("SELECT * FROM resource_item")
    assert rid == item["id"]
    assert item["share_url"] == (original if first == "telegram" else link)
    assert item["share_hash"] == resource_share_hash(item["share_url"])
    assert sorted(row[0] for row in conn.execute(
        "SELECT provider FROM resource_origin WHERE resource_id=?", (rid,),
    )) == ["pansou", "rss", "telegram"]
    other, _ = engine.resources.ingest("telegram", "Series S01E01", link[:-1] + "c")
    assert other != rid
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_long_tracker_lists_are_stripped_before_the_storage_limit():
    from app.contracts.external_sources import ExternalSourceTest
    from app.services.external_feed import _feed

    source = ExternalSourceTest(kind="rss", url="https://example.org/rss")
    link = "magnet:?xt=urn:btih:" + "ab" * 20
    trackers = "&amp;tr=https://example.org/private" * 380
    xml = f"<rss><channel><item><title>Series S01E01</title><link>{link}{trackers}</link></item></channel></rss>"
    feed = _feed(_xml(xml.encode()), httpx.Headers(), source)
    entry, = feed.entries.values()
    assert entry.link.url == link


def test_download_index_survives_transaction_rollback_and_rowid_reuse(setup):
    from app.transactions import repository_write

    conn, engine, _, _ = setup
    catalog = engine.resources
    link = "magnet:?xt=urn:btih:" + "a" * 40
    with pytest.raises(RuntimeError, match="abort"):
        with repository_write(conn):
            original, _ = catalog.ingest("pansou", "Series", link)
            assert catalog.ingest("telegram", "Series", link + "&dn=test")[0] == original
            raise RuntimeError("abort")
    assert not conn.execute("SELECT 1 FROM resource_item").fetchone()
    ed2k = "ed2k://|file|test.mkv|100|" + "b" * 32 + "|/"
    replacement, _ = catalog.ingest("telegram", "Series", ed2k)
    assert catalog.ingest("rss", "Series", ed2k.replace("test", "another"))[0] == replacement
    assert catalog.ingest("rss", "Series", link + "&dn=different")[0] not in {original, replacement}
    assert conn.execute("SELECT count(*) FROM resource_item").fetchone()[0] == 2


def test_manual_batch_resumes_only_unfinished_subscriptions(setup, monkeypatch):
    from app.services.episode_gaps import Evidence
    from app.services.library_inventory import InventoryUnavailable

    conn, engine, center, task = setup
    sub = {**engine.subscription_repo.get(task["subscription_id"]), "id": "second",
           "title": "另一部剧", "tmdb_id": 902}
    engine.subscription_repo.add(sub)
    other, _ = engine.store.create_task(sub, 1, 1)
    asyncio.run(engine._search(other))
    checked = []
    async def discover(self, job, subscription, current, deep):
        assert deep
        checked.append(current["id"])
        if len(checked) == 1:
            return [Evidence("PanSou", subscription["title"], "深度搜索", 0, "限流", False)]
        return [Evidence("PanSou", subscription["title"], "深度搜索", 0, "已检索")]

    monkeypatch.setattr(type(center.gap_jobs), "discover", discover)
    jid = center.enqueue_gap_search([task["id"], other["id"]], True)
    reader = engine.snapshots.local_reader
    with monkeypatch.context() as blocked:
        def local_reader():
            if checked:
                raise InventoryUnavailable("inventory_not_current", reason="scan_in_progress")
            return reader()
        blocked.setattr(engine.snapshots, "local_reader", local_reader)
        asyncio.run(center._worker_step(None))
    assert center.store.get(jid)["state"] == "waiting_retry" and len(checked) == 1
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=NULL WHERE id=?", (jid,))
    asyncio.run(center._worker_step(None))
    assert center.store.get(jid)["state"] == "succeeded"
    assert center.store.get(jid)["stage"] == "gap_partial"
    assert len(checked) == 2 and set(checked) == {task["id"], other["id"]}


def test_episode_work_persists_across_views_and_deduplicates_replayed_request(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from uuid import uuid4
    from app.job_center.media_projection import MediaJobProjection
    from app.routes import episode_gaps
    from app.services.episode_gaps import Evidence

    conn, engine, center, task = setup
    api = FastAPI()
    services = SimpleNamespace(db_conn=SimpleNamespace(connection=lambda: conn),
                               library=lambda: engine.snapshots, api_jobs=center, api_pipeline=engine)
    api.include_router(episode_gaps.create_router(services))
    token = str(uuid4())
    base = "/subscriptions/gaps/refresh"
    payload = {"taskIds": [task["id"]], "requestId": token}
    async def discover(self, job, sub, current, deep):
        assert current["id"] == task["id"]
        return [Evidence("Test", "测试", "单集", 0, "已检索")]

    monkeypatch.setattr(type(center.gap_jobs), "discover", discover)
    with TestClient(api) as client:
        assert client.post(base, json={"taskIds": []}).status_code == 422
        assert client.get(f"{base}/{token}").status_code == 404
        first = client.post(base, json=payload).json()
        assert first["acceptedCount"] == 1
        assert client.get(f"{base}/{token}").json() == first
        queued = client.get("/subscriptions/gaps?filter=processing").json()["items"][0]
        detail = MediaJobProjection(conn, engine.store).detail(task["id"])
        assert queued["episodeWork"] == detail["episodeWork"]
        assert queued["episodeWork"]["state"] == "queued"
        assert not queued["requiresDecision"] and not queued["canSearch"]
        assert not detail["canSearchGap"]
        assert client.post(base, json={**payload, "deep": True}).status_code == 409
        assert client.post(base, json={**payload, "requestId": str(uuid4())}).json() == first
        asyncio.run(center._worker_step(None))
        assert client.post(base, json=payload).json() == first
        row = client.get("/subscriptions/gaps?filter=all").json()["items"][0]
        assert row["group"] == "unavailable"
        assert row["episodeWork"]["result"] == "本轮未找到资源"
        assert row["episodeWork"] == MediaJobProjection(conn, engine.store).detail(task["id"])["episodeWork"]
        assert conn.execute("SELECT count(*) FROM job_run WHERE kind='episode_gap_search'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 0


def test_gap_link_wait_and_scheduled_hold_are_not_manual_decisions():
    from app.services.episode_gap_query import _state

    task = {"state": "pending_search", "episode_hold_reason": None, "gap_status": None}
    assert _state(task, {"reason": "link_backoff"}, True) == ("processing", "等待自动核对资源链接")
    assert _state({**task, "episode_hold_reason": "unknown"}, {}, False)[0] == "waiting"
    assert _state({**task, "episode_hold_reason": "scheduled"}, {}, False) == ("waiting", "等待计划播出")


def test_scoped_gap_closes_after_independent_local_delivery_without_requeue(setup):
    """Between the detail read and manual action a new, signed STRM reaches the active catalog."""
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.application.asset_inventory import scan_root
    from app.config import AppPaths
    from app.routes.episode_gaps import create_router
    from app.services.strm import build_strm_url
    from app.services.episode_identity.inventory_backfill import backfill_inventory_page

    conn, engine, center, task = setup
    services = SimpleNamespace(db_conn=SimpleNamespace(connection=lambda: conn),
                               library=lambda: engine.snapshots, api_jobs=center, api_pipeline=engine)
    app = FastAPI()
    app.include_router(create_router(services))
    scope = {"subscriptionId": task["subscription_id"], "season": 1, "episode": 1}
    with TestClient(app) as client:
        assert client.get("/subscriptions/gaps", params=scope).json()["total"] == 1
        key = AppPaths.STRM_KEY.read_bytes()
        show = Path(engine.config.localMediaRoot) / "剧集" / "测试剧 {tmdb-901}"
        season = show / "Season 1"
        season.mkdir(parents=True)
        (show/"tvshow.nfo").write_text("<tvshow><tmdbid>901</tmdbid></tvshow>")
        target = season / "S01E01.strm"
        target.write_text(build_strm_url("http://media.invalid", "/Media/example.mkv", "fixture", "drive", key=key))
        target.with_suffix(".nfo").write_text("<episodedetails><season>1</season><episode>1</episode></episodedetails>")
        root_id = engine.config.inventory["rootId"]
        assert scan_root(conn, root_id, signing_key=key)["status"] == "published"
        before = conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0]
        blocked = client.get("/subscriptions/gaps", params=scope).json()
        assert blocked["inventoryBlocked"] == 1 and not blocked["items"]
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds":[task["id"]]}).status_code == 409
        scan = conn.execute("SELECT published_scan_id FROM asset_root WHERE id=?", (root_id,)).fetchone()[0]
        backfill_inventory_page(conn, root_id, scan, checkpoint=lambda: None)
        assert engine.snapshots.present_episodes(901) == {(1, 1)}
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds":[task["id"]]}).status_code == 409
        empty = client.get("/subscriptions/gaps", params=scope).json()
        assert empty["scope"] == scope and empty["items"] == [] and empty["counts"]["all"] == 0
        assert conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == before
        assert not conn.execute("SELECT 1 FROM transfer_job").fetchone() and target.is_file()


@pytest.mark.parametrize("payload,stage,status,attempts", [
    ({"code": 0, "message": "success", "data": {"total": 0}}, "gap_empty", "unavailable", 1),
    ({"code": 0, "data": {"total": 4}}, "gap_partial", "partial", 1),
    ({"code": 429}, "gap_partial", "partial", 0),
])
def test_gap_result_distinguishes_empty_incomplete_and_rate_limit(setup, monkeypatch, payload, stage, status, attempts):
    from app.services.pansou import PansouSearchEngine

    conn, engine, center, task = setup
    provider = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)))
    monkeypatch.setattr(engine, "_pansou", lambda: provider)
    job_id = center.enqueue_gap_search([task["id"]], False)
    asyncio.run(center._worker_step(None))
    job = center.store.get(job_id)
    assert (job["state"], job["stage"]) == ("succeeded", stage)
    plan = conn.execute("SELECT status, attempts FROM episode_gap_plan WHERE task_id=?", (task["id"],)).fetchone()
    assert tuple(plan) == (status, attempts)
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_partial_deep_search_rotates_alias_without_alternate_numbers(setup, monkeypatch):
    from app.services.episode_gaps import Evidence

    _, engine, center, task = setup
    monkeypatch.setattr("app.job_center.gap_jobs.subscription_titles", lambda _: ["剧名", "别名"])
    monkeypatch.setattr("app.job_center.gap_jobs.alternate_numbers", lambda *_: [])
    search = AsyncMock(return_value=Evidence("PanSou", "剧名", "深度搜索", 0, "查询失败", False, queried=True))
    gaps = center.gap_jobs
    monkeypatch.setattr(gaps, "pansou", search)
    sub = engine.subscription_repo.get(task["subscription_id"])
    for attempt in (0, 1):
        asyncio.run(gaps.discover({"mode": "deep"}, sub, {**task, "gap_attempts": attempt}, True))
    assert [call.args[1] for call in search.await_args_list] == ["剧名", "别名"]


@pytest.mark.parametrize("failure", ["original_transfer_failed", "provider_unconfirmed"])
def test_protected_gap_is_neither_a_decision_nor_scheduled_search(setup, failure):
    conn, engine, _, task = setup
    engine.store.set_fields(task["id"], state="failed", failure_code=failure)
    page = gap_page(conn, engine.snapshots, limit=30, offset=0, group="protected")
    assert page["counts"]["waiting"] == 0 and page["counts"]["protected"] == 1
    gap, = page["items"]
    assert gap["watchReason"] and not gap["requiresDecision"] and not gap["canSearch"]
    assert not gap["nextSearchAt"] and not gap["decisionLabel"]


def test_historical_transfer_does_not_advertise_current_wait_or_next_check(setup):
    from app.job_center.media_projection import MediaJobProjection
    conn, engine, _, task = setup
    with conn:
        conn.execute("""INSERT INTO transfer_job(id,url,url_hash,drive_id,target_dir,state,
            receive_phase,provider_receive_state,submitted_at,provider_next_check_at,created_at,updated_at)
            VALUES ('receipt','https://example.invalid/test','u','d','/x','completed',
               'completed','pending','2026-12-05T00:00:00Z','2026-12-06T00:00:00Z','2026-12-05','2026-12-06')""")
    projection = MediaJobProjection(conn, engine.store)
    info = projection._transfer_summary(dict(task, state="failed", transfer_job_id="receipt"))
    assert info["historicalTransfer"] and info["providerState"] == "pending"
    assert info["elapsedSeconds"] is None and info["nextCheckAt"] is None
    assert conn.execute("SELECT state,provider_receive_state FROM transfer_job").fetchone()[:] == ("completed", "pending")


def test_shared_channel_hits_are_not_decisions_for_each_gap(setup, monkeypatch):
    """One title lookup returned hits. No per-episode match/transfer was made."""
    from app.job_center.media_projection import MediaJobProjection
    from app.services.episode_gaps import Evidence
    from app.services.gap_activity import CHANNEL_HITS, CHANNEL_HISTORY, LEGACY_CHANNEL_HITS

    conn, engine, center, first = setup
    sub = engine.subscription_repo.get(first["subscription_id"])
    other, _ = engine.store.create_task(sub, 1, 2)
    asyncio.run(engine._search(other))
    ids = [first["id"], other["id"]]
    discover = AsyncMock(return_value=[Evidence("Fixture", "测试剧", "全剧", 17, "已检索")])
    monkeypatch.setattr(type(center.gap_jobs), "discover", discover)
    jid = center.enqueue_gap_search(ids, False)
    asyncio.run(center._worker_step(None))
    assert discover.await_count == 1
    job = center.store.get(jid)
    assert (job["state"], job["stage"]) == ("succeeded", "gap_hits")
    def relation_titles():
        return [r[0] for r in conn.execute(
            "SELECT title FROM job_relation WHERE job_id=? AND relation_type='gap_search'", (jid,))]
    assert relation_titles() == [CHANNEL_HITS] * 2
    def verify_rows():
        page = gap_page(conn, engine.snapshots, limit=30, offset=0, group="all")
        rows = {r["taskId"]: r for r in page["items"]}
        assert set(rows) == set(ids)
        for tid, row in rows.items():
            assert row["group"] == "unavailable" and row["reason"] == "尚无已核对的本集资源"
            assert row["nextSearchAt"] and not row["requiresDecision"] and not row["decisionLabel"]
            assert (row["episodeWork"]["resultScope"], row["episodeWork"]["result"]) == ("channels", CHANNEL_HISTORY)
            assert row["episodeWork"] == MediaJobProjection(conn, engine.store).detail(tid)["episodeWork"]
            assert row["searches"][0]["hits"] == 17 and row["searches"][0]["scope"] == "全剧"
        assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
        assert not conn.execute("SELECT 1 FROM asset_delivery_receipt").fetchone()
    verify_rows()
    # Legacy stored text is human-readable evidence, not a decision. Do not migrate/rewrite.
    with conn:
        conn.execute("UPDATE job_relation SET title=? WHERE job_id=? AND relation_type='gap_search'",
                     (LEGACY_CHANNEL_HITS, jid))
    before = conn.total_changes
    verify_rows()
    assert relation_titles() == [LEGACY_CHANNEL_HITS] * 2 and conn.total_changes == before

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
    assert "PRIVATE" not in str(src) and "1234" not in str(src)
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
        asyncio.run(center._execute(center.store.acquire()))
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
                               library=lambda: engine.snapshots, api_jobs=center)
    api = FastAPI()
    for route in (episode_gaps, external_sources):
        api.include_router(route.create_router(services))
    with TestClient(api) as client:
        assert client.get("/subscriptions/gaps").json()["total"] == 1
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds": ["gone"]}).status_code == 409
        assert client.post("/subscriptions/gaps/refresh", json={"taskIds": [task["id"]]}).json()["jobId"]
        result = client.post("/api/v1/external-sources", json={"url": "https://example.com/?token=private"})
        assert result.status_code == 422 and "private" not in result.text

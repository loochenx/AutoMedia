"""The worker can resume a search without publishing a partial result."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.job_center import JobCenter
from app.services.pansou import PansouSearchEngine, PansouSearchError, ResourceHit
from current_pipeline import engine_for, movie_subscription


@pytest.mark.parametrize("payload", [
    {"merged_by_type": {"115": [{"url": "abc", "note": "测试剧"}]}},
    {"code": 0, "data": {"mergedByType": {"115": [{"url": "abc", "note": "测试剧"}]}}},
    {"data": [{"path": "abc", "name": "测试剧"}]},
    [{"link": "abc", "title": "测试剧"}],
])
def test_search_accepts_wrapped_and_unwrapped_results(payload):
    assert PansouSearchEngine._parse(payload) == [ResourceHit("测试剧", "code115://abc")]


@pytest.mark.parametrize("payload", [
    {"code": 429, "data": {"merged_by_type": {}}},
    {"success": False, "data": []},
    {"error": "failure", "data": []},
    {"data": {}},
    {"merged_by_type": {"115": "failure"}},
    {"mergedByType": {"115": [{"url": "https://not115.example/s/abc"}]}},
])
def test_search_errors_cannot_publish_empty_success(payload):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    engine = PansouSearchEngine("http://pansou.test", transport=transport)
    with pytest.raises(PansouSearchError) as exc:
        asyncio.run(engine.search("测试剧"))
    if payload.get("code") == 429:
        assert exc.value.status_code == 429


def test_fetch_lease_takeover_fences_stale_results(tmp_path):
    conn, engine = engine_for(tmp_path)
    catalog = engine.resources
    catalog.schedule_fetch("pansou", "测试剧", "tv", 1, priority=5, reason="manual")
    stale = catalog.acquire_fetch(lease_seconds=-1)
    current = catalog.acquire_fetch()
    assert current["id"] == stale["id"]
    assert catalog.acquire_fetch() is None
    catalog.finish_fetch(current, "success")
    with pytest.raises(ValueError, match="resource_fetch_lease_lost"):
        catalog.finish_fetch(stale, "failed", error_code="unavailable")
    assert catalog.query("pansou", "测试剧", "tv", 1)["state"] == "success"
    conn.close()


def test_ingest_failure_rolls_back_cache_and_all_hits_then_resumes(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    catalog = engine.resources
    catalog.schedule_fetch("pansou", "测试剧", "tv", 1, priority=5, reason="manual")
    hits = [ResourceHit(f"测试剧 S01E0{n}", f"https://115.com/s/hit-{n}") for n in (1, 2)]
    search = AsyncMock(return_value=hits)
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    ingest = catalog._origins.ingest

    def interrupt(provider, title, link, **kwargs):
        if link == hits[1].link:
            raise InterruptedError
        return ingest(provider, title, link, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(catalog._origins, "ingest", interrupt)
        with pytest.raises(InterruptedError):
            asyncio.run(engine.process_resource_fetch())
    assert not conn.in_transaction
    assert catalog.query("pansou", "测试剧", "tv", 1) is None
    assert conn.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 0
    with conn:
        conn.execute("UPDATE resource_fetch_job SET lease_until=NULL")
    engine._last_pansou_fetch_at = None
    asyncio.run(engine.process_resource_fetch())
    assert catalog.query("pansou", "测试剧", "tv", 1)["result_count"] == 2
    assert conn.execute("SELECT COUNT(*) FROM resource_query_result").fetchone()[0] == 2
    conn.close()


def test_prewarm_joins_existing_query_and_reuses_its_completion_after_restart(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription(), "original_title": None}
    engine.subscription_repo.add(sub)
    shared = engine.resources.schedule_fetch(
        "pansou", sub["title"], "movie", 0, priority=5, reason="manual",
    )
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    center = JobCenter(conn, engine, SimpleNamespace())
    parent = center.enqueue_prewarm(sub["id"])["jobId"]
    for _ in range(2):
        job = center.store.acquire()
        assert job["id"] == parent
        asyncio.run(center._execute(job))
        assert [row["item_id"] for row in center.store.relations(parent)] == [shared["jobId"]]
        assert engine.resource_refresh_state(sub["id"])["last_result"] == "queried"
        center.store.recover()
    search.assert_awaited_once()
    conn.close()

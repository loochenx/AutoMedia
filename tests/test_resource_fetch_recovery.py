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


def test_pansou_omitted_empty_groups_are_cached_as_success(tmp_path, monkeypatch):
    wire = b'{"code":0,"message":"success","data":{"total":0}}'
    assert len(wire) == 49
    conn, engine = engine_for(tmp_path)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=wire)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(engine, "_pansou", lambda: PansouSearchEngine("http://pansou.test", transport=transport))
    catalog = engine.resources
    try:
        catalog.schedule_fetch("pansou", "沙丘3", "movie", 0, priority=5, reason="subscription_refresh")
        asyncio.run(engine.process_resource_fetch())
        row = catalog.query("pansou", "沙丘3", "movie", 0)
        assert (row["state"], row["result_count"], row["error_code"]) == ("success", 0, None)
        result = catalog.schedule_fetch("pansou", "沙丘3", "movie", 0, priority=5, reason="subscription_refresh")
        assert result["cached"] and not result["jobId"]
        assert len(requests) == 1
        assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    finally:
        conn.close()


@pytest.mark.parametrize("change", [
    {"code": 429}, {"code": False}, {"partial": True}, {"message": "failure"}, {"success": False},
    {"data": {"total": False}}, {"data": {"total": "0"}}, {"data": {"total": 1}},
    {"data": {"total": 0, "merged_by_type": None}}, {"data": {"total": 0, "error": "SECRET"}},
])
def test_ambiguous_results_are_never_cached_as_empty(change, caplog):
    payload = {"code": 0, "message": "success", "data": {"total": 0}, **change}
    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)))
    with pytest.raises(PansouSearchError):
        asyncio.run(engine.search("SECRET"))
    assert "SECRET" not in caplog.text
    assert "bytes=" in caplog.text


@pytest.mark.parametrize("retry_after", [7200, 86400, 315537897600])
def test_unavailable_resource_fetch_honors_long_retry_after(tmp_path, monkeypatch, retry_after):
    from datetime import datetime, timedelta, timezone
    from app.resource_catalog import fetch
    from app.retry_after import not_before
    conn, engine = engine_for(tmp_path)
    catalog = engine.resources
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(fetch, "utcnow", lambda: now)
    catalog.schedule_fetch("pansou", "测试剧", "tv", 1, priority=5, reason="manual")
    job = catalog.acquire_fetch()
    catalog.finish_fetch(job, "failed", error_code="unavailable", retry_after=retry_after)
    assert catalog.query("pansou", "测试剧", "tv", 1)["expires_at"] == not_before(now, retry_after).isoformat()
    conn.close()


def test_503_from_resource_fetch_worker_does_not_queue_early_retry(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    conn, engine = engine_for(tmp_path)
    catalog = engine.resources
    start = datetime.now(timezone.utc)
    search = AsyncMock(side_effect=PansouSearchError("provider unavailable", 503, 86400))
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    catalog.schedule_fetch("pansou", "测试剧", "tv", 1, priority=5, reason="manual")
    asyncio.run(engine.process_resource_fetch())
    row = catalog.query("pansou", "测试剧", "tv", 1)
    assert row["error_code"] == "unavailable"
    assert datetime.fromisoformat(row["expires_at"]) >= start + timedelta(days=1)
    assert catalog.schedule_fetch("pansou","测试剧","tv",1,priority=5,reason="automatic")["cached"]
    asyncio.run(engine.process_resource_fetch())
    search.assert_awaited_once()
    conn.close()

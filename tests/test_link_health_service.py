"""Provider-independent link health and resource job boundaries."""

import asyncio
from datetime import timedelta
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.config import AppPaths
from app.db import Database
from app.domain import resource_url_hash
from app.job_center.constants import _JobDeferred
from app.job_center.resource_link_jobs import ResourceLinkCheckJob
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services.link_health import LinkHealthService
from app.services.pansou import LinkCheck, PansouSearchEngine, PansouSearchError


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    Database.initialize()
    conn = Database.connect()
    yield conn, PipelineStore(conn), ResourceCatalog(conn), JobStore(conn)
    conn.close()


def cached(store, url, *, seconds=3600, state="ok"):
    store.cache_link_health([{"url": url, "state": state, "summary": "缓存结果",
                             "checked_at": iso(), "expires_at": iso(utcnow() + timedelta(seconds=seconds))}])


def client_with_result(conn, *, state="bad"):
    async def check(requests):
        assert not conn.in_transaction, "link I/O cannot run inside a write transaction"
        await asyncio.sleep(0)
        return [LinkCheck(url=item["url"], state=state, summary="新结果", checked_at=iso(),
                          expires_at=iso(utcnow() + timedelta(minutes=30))) for item in requests]
    return SimpleNamespace(split_share_link=PansouSearchEngine.split_share_link,
                           check_links=AsyncMock(side_effect=check))


def test_valid_access_code_cache_needs_no_checker(storage):
    _conn, store, _resources, _jobs = storage
    full = "https://115.com/s/cached?password=1357"
    cached(store, full)
    factory = Mock(side_effect=AssertionError("cache must avoid provider construction"))
    result = asyncio.run(LinkHealthService(store, factory).check_links([
        {"url": "https://115.com/s/cached", "_access_code": "1357"},
    ]))
    assert result[resource_url_hash(full)]["state"] == "ok"
    factory.assert_not_called()


def test_force_gets_fresh_verdict_even_when_the_old_one_allowed_transfer(storage):
    conn, store, _resources, _jobs = storage
    url = "https://115.com/s/force"
    cached(store, url)
    client = client_with_result(conn)
    result = asyncio.run(LinkHealthService(store, lambda: client).check_links([{"url": url}], force=True))
    assert result[resource_url_hash(url)]["state"] == "bad"
    client.check_links.assert_awaited_once()
    assert not conn.in_transaction


def test_access_codes_are_separate_and_existing_service_reads_replaced_checker(storage):
    conn, store, _resources, _jobs = storage
    url = "https://115.com/s/code-change"
    cached(store, url + "?password=old")
    current = {"client": client_with_result(conn)}
    service = LinkHealthService(store, lambda: current["client"])
    first = asyncio.run(service.check_links([{"url": url, "_access_code": "new"}]))
    assert len(first) == 1 and first[resource_url_hash(url + "?password=new")]["state"] == "bad"
    assert store.link_health_for([url + "?password=old"])[resource_url_hash(url + "?password=old")]["state"] == "ok"
    current["client"] = client_with_result(conn, state="ok")
    refreshed = asyncio.run(service.check_links([{"url": url, "_access_code": "new"}], force=True))
    assert refreshed[resource_url_hash(url + "?password=new")]["state"] == "ok"
    current["client"].check_links.assert_awaited_once()


def test_same_url_with_different_codes_is_unambiguous_in_every_provider_batch(storage):
    _conn, store, _resources, _jobs = storage
    url = 'https://115.com/s/shared'
    async def check(requests):
        assert len({item['url'] for item in requests}) == len(requests)
        return [LinkCheck(url=item['url'], state='ok' if item.get('password') == 'correct' else 'bad',
                          checked_at=iso()) for item in reversed(requests)]
    client = SimpleNamespace(split_share_link=PansouSearchEngine.split_share_link,
                             check_links=AsyncMock(side_effect=check))
    result = asyncio.run(LinkHealthService(store, lambda: client).check_links([
        {'url': url, '_access_code': 'correct'}, {'url': url, '_access_code': 'wrong'},
        {'url': url, '_access_code': 'correct'},
        {'url': 'https://115.com/s/other', '_access_code': 'correct'},
    ]))
    assert result[resource_url_hash(url + '?password=correct')]['state'] == 'ok'
    assert result[resource_url_hash(url + '?password=wrong')]['state'] == 'bad'
    assert client.check_links.await_count == 2


def test_expired_or_missing_result_gets_bounded_uncertain_cache(storage):
    conn, store, _resources, _jobs = storage
    url = "https://115.com/s/missing"
    cached(store, url, seconds=-1)
    client = SimpleNamespace(split_share_link=PansouSearchEngine.split_share_link,
                             check_links=AsyncMock(return_value=[]))
    before = utcnow()
    result = asyncio.run(LinkHealthService(store, lambda: client).check_links([{"url": url}]))
    row = result[resource_url_hash(url)]
    assert row["state"] == "uncertain" and row["cache_hit"] == 0
    assert before + timedelta(minutes=29) < parse_iso(row["expires_at"]) < utcnow() + timedelta(minutes=31)
    assert not conn.in_transaction


def test_non_share_inputs_do_not_construct_checker_and_due_share_requires_it(storage):
    _conn, store, _resources, _jobs = storage
    factory = Mock(return_value=None)
    service = LinkHealthService(store, factory)
    assert asyncio.run(service.check_links([{"url": "magnet:?xt=urn:btih:abc"}])) == {}
    factory.assert_not_called()
    with pytest.raises(PansouSearchError, match="盘搜地址未配置"):
        asyncio.run(service.check_links([{"url": "https://115.com/s/need-check"}]))


def test_provider_failure_preserves_existing_health(storage):
    _conn, store, _resources, _jobs = storage
    url = "https://115.com/s/error"
    cached(store, url)
    previous = store.link_health_for([url])
    client = SimpleNamespace(split_share_link=PansouSearchEngine.split_share_link,
                             check_links=AsyncMock(side_effect=PansouSearchError("暂时不可用", 503)))
    with pytest.raises(PansouSearchError):
        asyncio.run(LinkHealthService(store, lambda: client).check_links([{"url": url}], force=True))
    assert store.link_health_for([url]) == previous


def job_fixture(storage, *, count=1, force=False):
    _conn, pipeline, resources, jobs = storage
    identifiers = []
    for index in range(count):
        url = f"https://115.com/s/job-{index}"
        identifier, _ = resources.ingest("telegram", f"资源 {index}", url, source_key=f"telegram:{index}", access_code="1357")
        identifiers.append(identifier)
        cached(pipeline, url + "?password=1357")
    job = jobs.enqueue(module="resources", kind="resource_link_check", title="链接检测", source="manual",
                       metadata={"resourceIds": identifiers, "force": force})["job"]
    return job, identifiers


def test_job_uses_chunks_checkpoints_and_relates_each_resource_once(storage):
    conn, _pipeline, resources, jobs = storage
    job, identifiers = job_fixture(storage, count=101)
    requests, checkpoints = [], []
    async def check(candidates):
        assert not conn.in_transaction
        requests.append(candidates)
        return {}
    stage = ResourceLinkCheckJob(jobs, resources, check, checkpoints.append, Mock())
    asyncio.run(stage.execute(job))
    assert [len(chunk) for chunk in requests] == [100, 1]
    assert checkpoints == [job["id"], job["id"]]
    assert jobs.get(job["id"])["progress_current"] == 101
    assert {row["item_id"] for row in jobs.relations(job["id"])} == set(identifiers)


def test_forced_job_invalidates_only_its_selected_cache_before_io(storage):
    conn, pipeline, resources, jobs = storage
    job, identifiers = job_fixture(storage, force=True)
    unrelated = "https://115.com/s/unrelated"
    cached(pipeline, unrelated)
    async def check(candidates):
        assert not conn.in_transaction
        assert pipeline.link_health_for([candidates[0]["url"] + "?password=1357"]) == {}
        assert pipeline.link_health_for([unrelated])
        return {}
    asyncio.run(ResourceLinkCheckJob(jobs, resources, check, Mock(), Mock()).execute(job))
    assert len(jobs.relations(job["id"])) == len(identifiers)


def test_job_deferral_and_cancellation_do_not_record_completed_validation(storage):
    conn, _pipeline, resources, jobs = storage
    job, _identifiers = job_fixture(storage)
    error = PansouSearchError("暂时不可用", 503)
    defer = Mock(side_effect=_JobDeferred())
    checker = AsyncMock(side_effect=error)
    with pytest.raises(_JobDeferred):
        asyncio.run(ResourceLinkCheckJob(jobs, resources, checker, Mock(), defer).execute(job))
    defer.assert_called_once_with(job, error)
    assert jobs.relations(job["id"]) == []
    assert conn.execute("SELECT COUNT(*) FROM resource_validation_event WHERE job_id=?", (job["id"],)).fetchone()[0] == 0
    cancelled_checker = AsyncMock()
    with pytest.raises(RuntimeError, match="cancelled"):
        asyncio.run(ResourceLinkCheckJob(jobs, resources, cancelled_checker,
                                        Mock(side_effect=RuntimeError("cancelled")), Mock()).execute(job))
    cancelled_checker.assert_not_awaited()
    assert jobs.relations(job["id"]) == []
    assert conn.execute("SELECT COUNT(*) FROM resource_validation_event WHERE job_id=?", (job["id"],)).fetchone()[0] == 0


def test_job_rejects_cross_connection_resources(storage):
    _conn, _pipeline, _resources, jobs = storage
    other = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="link_check_connection_mismatch"):
            ResourceLinkCheckJob(jobs, ResourceCatalog(other), AsyncMock(), Mock(), Mock())
    finally:
        other.close()

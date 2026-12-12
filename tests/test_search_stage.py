"""Run local selection with explicit capabilities and real persistent stores."""

import asyncio
from dataclasses import replace
from datetime import timedelta
import gc
import sqlite3
import weakref

import pytest

from app.config import AppPaths
from app.db import Database, SubscriptionRepo
from app.domain import TaskState
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services.pipeline_search import NO_LOCAL_RESOURCE, SearchDependencies, SearchStage
from current_pipeline import engine_for, movie_subscription


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    Database.initialize()
    conn = Database.connect()
    repository = SubscriptionRepo(conn)
    subscription = movie_subscription("standalone-search")
    repository.add(subscription)
    store, resources = PipelineStore(conn), ResourceCatalog(conn)
    stage = SearchStage(SearchDependencies(store, resources, lambda identifier: next(row for row in repository.fetch_all() if row["id"] == identifier)))
    task, _ = store.create_task(subscription, 0, 0)
    yield stage, task, subscription
    conn.close()


def ingest(stage, suffix="first"):
    url = f"https://115.com/s/{suffix}"
    stage.resources.ingest("pansou", "测试电影 Test Movie 2026 1080p", url,
                           source_key=f"standalone:{suffix}", source_name="PanSou")
    return url


def test_standalone_search_selects_local_candidate_without_engine(standalone):
    stage, task, _ = standalone
    ingest(stage)
    asyncio.run(stage.run(task))
    saved = stage.store.get_task(task["id"])
    assert saved["state"] == TaskState.PENDING_TRANSFER.value
    assert saved["selected_candidate_id"]
    assert stage.store.conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0
    assert not stage.store.conn.in_transaction


def test_paused_subscription_is_read_when_stage_runs(standalone, monkeypatch):
    stage, task, _ = standalone
    with stage.store.conn:
        stage.store.conn.execute("UPDATE subscription SET enabled=0 WHERE id=?", (task["subscription_id"],))
    def forbidden(*args):
        raise AssertionError("paused subscription must not classify resources")
    monkeypatch.setattr(stage.resources, "classify_for_subscription", forbidden)
    asyncio.run(stage.run(task))
    assert stage.store.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value
    assert not stage.store.candidates(task["id"])


def test_empty_catalog_retains_wait_reason_without_duplicate_events(standalone):
    stage, task, _ = standalone
    for _ in range(2):
        asyncio.run(stage.run(stage.store.get_task(task["id"])))
        stage.store.wake_waiting_resources(task["tmdb_id"], task["media_kind"], 0)
    assert stage.store.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value
    assert [row["detail"] for row in stage.store.events(task["id"])].count(NO_LOCAL_RESOURCE) == 1


def test_dead_link_waits_for_expiry_and_later_returns_to_selection(standalone):
    stage, task, _ = standalone
    url = ingest(stage)
    expires = utcnow() + timedelta(hours=1)
    stage.store.cache_link_health([{"url": url, "state": "bad", "summary": "失效", "expires_at": iso(expires)}])
    asyncio.run(stage.run(task))
    waiting = stage.store.get_task(task["id"])
    assert waiting["state"] == TaskState.PENDING_SEARCH.value
    assert parse_iso(waiting["next_run_at"]) == expires
    assert "链接刚被判定失效" in stage.store.last_event_detail(task["id"])
    stage.store.cache_link_health([{"url": url, "state": "bad", "summary": "失效", "expires_at": iso(utcnow() - timedelta(seconds=1))}])
    asyncio.run(stage.run(waiting))
    assert stage.store.get_task(task["id"])["state"] == TaskState.PENDING_TRANSFER.value


def test_auto_excluded_candidates_require_manual_selection(standalone, monkeypatch):
    stage, task, subscription = standalone
    ingest(stage)
    candidates, _ = stage.candidates_and_dead_links(task, subscription)
    assert candidates
    monkeypatch.setattr(stage, "candidates_and_dead_links", lambda *args, **kwargs: ([{**candidates[0], "auto_excluded": True}], []))
    asyncio.run(stage.run(task))
    saved = stage.store.get_task(task["id"])
    assert saved["state"] == TaskState.AWAITING_SELECTION.value
    assert saved["selected_candidate_id"] is None


def test_search_rejects_capabilities_from_another_connection(standalone):
    stage, _, _ = standalone
    other = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="search_connection_mismatch"):
            SearchStage(replace(stage.dependencies, resources=ResourceCatalog(other)))
    finally:
        other.close()


def test_engine_does_not_cache_search_stage(tmp_path):
    conn, engine = engine_for(tmp_path)
    try:
        stage = engine.search
        reference = weakref.ref(stage)
        assert stage.store is engine.store and stage.resources is engine.resources
        assert not hasattr(stage, "engine")
        del stage
        gc.collect()
        assert reference() is None
    finally:
        conn.close()

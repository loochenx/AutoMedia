"""Scheduled inventory changes and worker selection must agree on a gap."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.job_center import JobCenter
from app.pipeline_store import iso, utcnow
from current_pipeline import engine_for, movie_subscription


def series(engine):
    tv = {**movie_subscription(), "kind": "tv", "title": "测试剧", "original_title": "",
          "season": 1, "category": "剧集"}
    engine.subscription_repo.add(tv)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 1}, first_air_date="2024-03-08", poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": 1, "title": "首集", "air_date": "2024-03-08", "aired": True},
        ]),
    )
    return tv


@pytest.mark.parametrize("scope", ["subscriptions", "missing", "disabled"])
def test_scheduled_new_gap_queues_only_automatic_prewarm_allowed_by_scope(tmp_path, scope):
    conn, engine = engine_for(tmp_path)
    try:
        tv = series(engine)
        engine.config.resourcePrewarmScope = scope
        center = JobCenter(conn, engine, SimpleNamespace())
        center.enqueue_reconcile(None, "scheduled")
        job = center.store.acquire()
        asyncio.run(center._execute(job))
        assert conn.execute("SELECT count(*) FROM pipeline_task").fetchone()[0] == 1
        rows = conn.execute("SELECT target_id,mode FROM job_run WHERE kind='resource_prewarm'").fetchall()
        assert [tuple(r) for r in rows] == ([] if scope == "disabled" else [(tv["id"], "inventory_new_missing")])
        assert engine.prewarm_subscription(tv, reason="manual", force=True) == 1
        assert engine.prewarm_subscription(tv, reason="manual", force=True) == 0
    finally:
        conn.close()


def test_dead_link_does_not_suppress_search_or_split_title_per_season(tmp_path):
    conn, engine = engine_for(tmp_path)
    try:
        tv = series(engine)
        task, _ = engine.store.create_task(tv, 1, 1)
        url = "https://115.com/s/first"
        engine.resources.ingest("pansou", "测试剧 S01E01 1080p", url, source_key="dead")
        engine.store.cache_link_health([{"url": url, "state": "bad", "summary": "失效",
                                         "expires_at": iso(utcnow() + timedelta(hours=4))}])
        asyncio.run(engine._search(task))
        assert engine.store.get_task(task["id"])["next_run_at"]
        assert engine.resource_refresh_eligibility(tv)["eligible"]
        assert [q["title"] for q in engine.resource_prewarm_queries(tv)] == ["测试剧"]
    finally:
        conn.close()

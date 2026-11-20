import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.subscription_commands import SubscriptionCommands
from app.application.subscription_progress import progress_status, subscription_progress
from app.job_center import JobCenter
from app.pipeline_store import iso
from app.services.tmdb import TMDBClient
from job_fixtures import pipeline_double
from test_pipeline_engine import _ready_for_submit, engine_for, movie_subscription


@pytest.mark.parametrize("change", ["pause", "archive", "during_baseline"])
def test_subscription_stop_fences_new_provider_submissions(tmp_path, monkeypatch, change):
    conn, engine = engine_for(tmp_path)
    task, _ = _ready_for_submit(monkeypatch, engine, "lifecycle")
    subscription_id = task["subscription_id"]
    commands = SubscriptionCommands(conn)

    async def baseline(_path):
        if change == "during_baseline":
            commands.archive(subscription_id)
        return []

    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"), list=baseline, offload=AsyncMock(),
    )
    monkeypatch.setattr(engine, "_drive", lambda _: ({"id": "drive"}, client))
    if change == "pause":
        commands.update_native(subscription_id, {"enabled": False})
    elif change == "archive":
        commands.archive(subscription_id)
    if change == "during_baseline":
        asyncio.run(engine.process(engine.store.acquire_next()))
        assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    assert engine.store.acquire_next() is None
    client.offload.assert_not_awaited()
    conn.close()


def test_scope_change_queues_reconciliation_before_work_resumes(tmp_path):
    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("scope"), "kind": "tv", "season": 1}
    engine.subscription_repo.add(sub)
    task, _ = engine.store.create_task(sub, 1, 1)
    engine.store.set_fields(task["id"], state="pending_transfer")
    commands = SubscriptionCommands(conn)
    commands.update_native(sub["id"], {"startEpisode": 2})
    updated = engine.subscription_repo.get(sub["id"])
    assert updated["reconcile_token"]
    assert engine.store.acquire_next() is None

    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 2}, first_air_date=None, poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": i, "air_date": "2000-01-01"} for i in (1, 2)
        ]),
    )
    result = asyncio.run(engine.reconcile_subscription(updated))
    assert [(task["season"], task["episode"]) for task in result["createdTasks"]] == [(1, 2)]
    assert engine.subscription_repo.get(sub["id"])["reconcile_token"] is None
    assert engine.store.acquire_next()["episode"] == 2
    conn.close()


def test_scheduled_movie_queues_only_when_due(tmp_path):
    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("scheduled"), "release_date": "2999-01-01"}
    engine.subscription_repo.add(sub)
    assert asyncio.run(engine.reconcile_subscription(sub))["created"] == 0
    with conn:
        conn.execute("UPDATE subscription SET release_date='2000-01-01' WHERE id=?", (sub["id"],))
    assert asyncio.run(engine.reconcile_subscription(engine.subscription_repo.get(sub["id"])))["created"] == 1
    conn.close()


def test_series_completion_requires_every_season_but_an_earlier_season_can_finish():
    sub = {"kind": "tv", "season": None, "start_episode": 1}
    manifest = {"season_counts_json": '{"1":1,"2":1}', "status": "Ended",
                "last_aired_season": 2, "fetched_at": iso()}
    episode = {"season": 1, "episode": 1, "air_date": "2000-01-01", "fetched_at": iso()}
    assert not subscription_progress(sub, [episode], {(1, 1)}, manifest).complete
    earlier = subscription_progress({**sub, "season": 1}, [episode], {(1, 1)},
                                    {**manifest, "status": "Returning Series"})
    assert progress_status("tv", earlier) == "ended"


def test_tmdb_success_cache_expires_and_manual_refresh_bypasses_it(monkeypatch):
    client = TMDBClient("mock")
    clock = [0]
    seasons = [1]

    def response(request):
        return httpx.Response(200, json={"seasons": [
            {"season_number": season, "episode_count": 1} for season in seasons
        ]})

    monkeypatch.setattr("app.services.tmdb.monotonic", lambda: clock[0])
    monkeypatch.setattr(client, "_httpx_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(response)))

    async def scenario():
        assert set((await client.tv_show_details(1)).expected_episodes) == {1}
        seasons.append(2)
        assert set((await client.tv_show_details(1)).expected_episodes) == {1}
        clock[0] = 1801
        assert set((await client.tv_show_details(1)).expected_episodes) == {1, 2}
        seasons.append(3)
        assert set((await client.tv_show_details(1, force=True)).expected_episodes) == {1, 2, 3}

    asyncio.run(scenario())


def test_full_reconciliation_retries_only_failed_subscriptions(tmp_path):
    conn, engine = engine_for(tmp_path)
    for index, name in enumerate(("other", "interrupted"), 901):
        engine.subscription_repo.add({**movie_subscription(name), "tmdb_id": index})
    completed = []

    async def reconcile(subscription, **_kwargs):
        name = subscription["id"]
        completed.append(name)
        if name == "interrupted" and completed.count(name) == 1:
            raise httpx.ReadTimeout("temporary")
        return {"createdTasks": []}

    engine.reconcile_subscription = reconcile
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    result = center.enqueue_reconcile()
    job_id = result["jobId"]
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(center._reconcile(center.store.get(job_id)))
    assert completed == ["interrupted", "other"]
    asyncio.run(center._reconcile(center.store.get(job_id)))
    assert completed == ["interrupted", "other", "interrupted"]
    conn.close()

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.subscription_commands import SubscriptionCommands
from app.application.asset_inventory import scan_root
from app.application.subscription_progress import progress_status, subscription_progress
from app.config import AppPaths
from app.job_center import JobCenter
from app.job_center.read_model import JobReadModel
from app.pipeline_store import iso, utcnow
from app.services.tmdb import TMDBClient
from job_fixtures import pipeline_double
from current_pipeline import ready_for_submit, engine_for, movie_subscription


@pytest.mark.parametrize("change", ["pause", "archive", "during_baseline"])
def test_subscription_stop_fences_new_provider_submissions(tmp_path, monkeypatch, change):
    conn, engine = engine_for(tmp_path)
    task, _ = ready_for_submit(monkeypatch, engine, "lifecycle")
    subscription_id = task["subscription_id"]
    commands = SubscriptionCommands(conn)

    async def baseline(_path, *, strict, fresh):
        if change == "during_baseline":
            commands.archive(subscription_id)
        return []

    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"), list=baseline,
        share_root_file_ids=AsyncMock(return_value=["file"]), offload=AsyncMock(),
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


def test_scope_resume_retries_when_inventory_becomes_current(tmp_path):
    conn, engine = engine_for(tmp_path)
    sub = movie_subscription("resume-retry")
    engine.subscription_repo.add(sub)
    task, _ = engine.store.create_task(sub)
    commands = SubscriptionCommands(conn)
    commands.update_native(sub["id"], {"enabled": False})
    commands.update_native(sub["id"], {"enabled": True})
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    job_id = conn.execute("SELECT id FROM job_run WHERE target_id=?", (sub["id"],)).fetchone()[0]
    scan_id = engine.snapshots.status()["scanId"]
    with conn:
        conn.execute("UPDATE asset_scan SET finished_at=? WHERE id=?", (iso(utcnow() - timedelta(hours=1)), scan_id))

    asyncio.run(center._worker_step("system"))
    waiting = center.store.get(job_id)
    assert waiting["state"] == "waiting_retry" and waiting["failure_code"] == "inventory_not_current"
    assert engine.store.acquire_next() is None
    with conn:
        conn.execute("UPDATE asset_scan SET finished_at=? WHERE id=?", (iso(), scan_id))
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    assert engine.subscription_repo.get(sub["id"])["reconcile_token"] is None
    assert engine.store.acquire_next()["id"] == task["id"]
    conn.close()


def test_manual_reconcile_waits_for_remounted_media_and_new_scan(tmp_path):
    conn, engine = engine_for(tmp_path)
    with conn:
        sub = {**movie_subscription("manual-inventory-wait"), "release_date": "2000-01-01"}
        engine.subscription_repo.add(sub)
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    job_id = center.enqueue_reconcile(sub["id"], "manual")["jobId"]
    library = engine.snapshots.local_reader()
    path = Path(library.configured_path)
    original = path.with_name("unmounted")
    path.rename(original)
    path.mkdir()

    asyncio.run(center._worker_step("system"))
    waiting = center.store.get(job_id)
    assert (waiting["state"], waiting["stage"], waiting["failure_code"]) == (
        "waiting_retry", "inventory", "inventory_binding_unavailable",
    )
    assert engine.store.list_tasks(subscription_id=sub["id"]) == []
    assert center.enqueue_reconcile(sub["id"], "manual")["jobId"] == job_id

    path.rmdir()
    original.rename(path)
    initial_scan = library.facts()["scanId"]
    with conn:
        conn.execute("UPDATE asset_scan SET finished_at=? WHERE id=?", (iso(utcnow() - timedelta(hours=1)), initial_scan))
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "waiting_retry"
    assert center.store.get(job_id)["failure_code"] == "inventory_not_current"
    assert engine.store.list_tasks(subscription_id=sub["id"]) == []

    new_scan = scan_root(conn, library.root_id, signing_key=AppPaths.STRM_KEY.read_bytes())
    assert new_scan["status"] == "published" and new_scan["id"] != initial_scan
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    # A new worker instance resumes the durable original job.
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    task, = engine.store.list_tasks(subscription_id=sub["id"])
    assert task["state"] == "pending_search"
    assert asyncio.run(engine.reconcile_subscription(engine.subscription_repo.get(sub["id"])))["created"] == 0
    assert [item["id"] for item in engine.store.list_tasks(subscription_id=sub["id"])] == [task["id"]]
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("mode", ["manual", "scope"])
def test_failed_future_season_does_not_prevent_dispatch_or_refetch_good_seasons(tmp_path, mode):
    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("whole-series"), "kind": "tv"}
    engine.subscription_repo.add(sub)

    async def season_episodes(_id, season):
        if season == 2 and not available:
            request = httpx.Request("GET", "https://example.invalid/tmdb/season/2")
            httpx.Response(404, request=request).raise_for_status()
        return [{"season": season, "episode": 1, "air_date": "2000-01-01"}]

    available = False
    episodes = AsyncMock(side_effect=season_episodes)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 1, 2: 1}, first_air_date=None, poster_path=None,
        )),
        season_episodes=episodes,
    )
    center = JobCenter(conn, pipeline_double(conn, engine), SimpleNamespace())
    if mode == "manual":
        job_id = center.enqueue_reconcile(sub["id"], "manual")["jobId"]
    else:
        commands = SubscriptionCommands(conn)
        commands.update_native(sub["id"], {"enabled": False})
        commands.update_native(sub["id"], {"enabled": True})
        job_id = conn.execute("SELECT id FROM job_run WHERE target_id=?", (sub["id"],)).fetchone()[0]
    asyncio.run(center._worker_step("system"))
    assert [task["season"] for task in engine.store.list_tasks(subscription_id=sub["id"])] == [1]
    assert center.store.get(job_id)["state"] == "waiting_retry"
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        tracked = JobReadModel(conn, center.store).track([f"job:{job_id}"])["items"][0]
    finally:
        conn.set_trace_callback(None)
    assert tracked["subscriptionId"] == sub["id"]
    assert not any("FROM job_event" in sql or "FROM job_relation" in sql for sql in statements)

    assert asyncio.run(engine.reconcile_subscription(engine.subscription_repo.get(sub["id"])))["seasonRetryAt"]
    assert [call.args[1] for call in episodes.await_args_list] == [1, 2]

    available = True
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
        conn.execute("UPDATE tmdb_season_retry SET next_retry_at=? WHERE tmdb_id=?", (iso(), sub["tmdb_id"]))
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    assert sorted(task["season"] for task in engine.store.list_tasks(subscription_id=sub["id"])) == [1, 2]
    assert [call.args[1] for call in episodes.await_args_list] == [1, 2, 2]
    assert conn.execute("SELECT COUNT(*) FROM tmdb_season_retry").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("numbers", [[1], [1, 1, 3], [0, 2, 3]])
def test_partial_season_keeps_good_cache_until_valid_refresh(tmp_path, numbers):
    from app.episode_store import EpisodeCache

    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("partial"), "kind": "tv", "season": 1}
    engine.subscription_repo.add(sub)
    cache = EpisodeCache(conn)
    rows = [{"season": 1, "episode": number} for number in (1, 2, 3)]
    cache.replace_tmdb_episodes(sub["tmdb_id"], rows)
    previous = cache.cached_episodes(sub["tmdb_id"])
    details = SimpleNamespace(expected_episodes={1: 3}, first_air_date=None, poster_path=None)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=details),
        season_episodes=AsyncMock(return_value=[{"season": 1, "episode": n} for n in numbers]),
    )
    assert asyncio.run(engine.reconcile_subscription(sub, force=True))["seasonRetryAt"]
    assert cache.cached_episodes(sub["tmdb_id"]) == previous
    details.expected_episodes = {1: 2}
    engine.tmdb.season_episodes.return_value = rows[:2]
    asyncio.run(engine.reconcile_subscription(sub, force=True))
    assert [r["episode"] for r in cache.cached_episodes(sub["tmdb_id"])] == [1, 2]
    assert not cache.season_retries(sub["tmdb_id"])
    conn.close()


def test_resource_refresh_finds_old_pending_work_but_respects_new_scope(tmp_path):
    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("resource-history"), "kind": "tv", "season": 1}
    engine.subscription_repo.add(sub)
    task, _ = engine.store.create_task(sub, 1, 1)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='waiting_resource',updated_at='2000-01-01' WHERE id=?", (task["id"],))
        conn.execute("""WITH RECURSIVE seq(n) AS (VALUES(2) UNION ALL SELECT n+1 FROM seq WHERE n<501)
            INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,created_at,updated_at)
            SELECT 'historic-'||n,?,901,'tv','fixture',1,n,'completed','2001-01-01','2001-01-01' FROM seq""", (sub["id"],))
    assert engine.resource_refresh_eligibility(sub)["waitingCount"] == 1
    with conn:
        conn.execute("UPDATE subscription SET start_episode=2 WHERE id=?", (sub["id"],))
    assert not engine.resource_refresh_eligibility(engine.subscription_repo.get(sub["id"]))["eligible"]
    conn.close()


def test_tmdb_english_title_extends_search_and_keeps_episode_checks(tmp_path, monkeypatch):
    from app.services.candidate_evidence import require_candidate_evidence

    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("english-title"), "kind": "tv", "season": 1,
           "title": "沧元图", "original_title": "滄元圖", "aliases": "已有别名"}
    engine.subscription_repo.add(sub)
    requests = []

    def tmdb_response(request):
        requests.append(request)
        if request.url.path.endswith("/season/1"):
            return httpx.Response(200, json={"episodes": [
                {"season_number": 1, "episode_number": 1, "air_date": "2000-01-01"},
            ]})
        return httpx.Response(200, json={
            "id": sub["tmdb_id"], "seasons": [{"season_number": 1, "episode_count": 1}],
            "translations": {"translations": [
                {"iso_639_1": "es", "iso_3166_1": "ES", "data": {"name": "Otro título"}},
                {"iso_639_1": "en", "iso_3166_1": "GB", "data": {"name": "The British Title"}},
                {"iso_639_1": "en", "iso_3166_1": "US", "data": {"name": "The Demon Hunter"}},
            ]},
        })

    tmdb = TMDBClient("test", base_url="https://tmdb.example")
    monkeypatch.setattr(tmdb, "_httpx_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(tmdb_response)))
    engine.tmdb = tmdb
    task, = asyncio.run(engine.reconcile_subscription(sub, force=True))["createdTasks"]
    saved = engine.subscription_repo.get(sub["id"])
    assert len(requests) == 2
    assert requests[0].url.params["append_to_response"] == "translations"
    assert saved["tmdb_english_title"] == "The Demon Hunter"
    assert saved["aliases"] == "已有别名"
    assert [row["title"] for row in engine.resource_prewarm_queries(saved)] == [
        "沧元图", "滄元圖", "已有别名", "The Demon Hunter",
    ]

    target = "magnet:?xt=urn:btih:" + "6" * 40
    wrong_ep = "magnet:?xt=urn:btih:" + "7" * 40
    engine.resources.ingest("pansou", "The Demon Hunter S01E01 1080p", target, source_key="right-episode")
    engine.resources.ingest("pansou", "The Demon Hunter S01E02 2160p", wrong_ep, source_key="wrong-episode")
    asyncio.run(engine.search.run(task))
    task = engine.store.get_task(task["id"])
    candidate = engine.store.selected_candidate(task["id"])
    assert task["state"] == "pending_transfer"
    assert candidate["transfer_url"] == target
    assert require_candidate_evidence(engine.store, task, candidate)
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
    stale = iso(utcnow() - timedelta(days=8))
    past = subscription_progress({**sub, "season": 1}, [{**episode, "fetched_at": stale}], {(1, 1)},
                                 {**manifest, "fetched_at": stale})
    assert progress_status("tv", past) == "ended"
    assert not past.schedule_current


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

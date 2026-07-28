import asyncio
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest

from app.db import Database, SubscriptionRepo
from app.domain import (
    CandidateMatcher,
    CandidateQuality,
    EpisodeFileMatcher,
    MissingEpisodeCalculator,
    TaskState,
    library_snapshot_status,
)
from app.pipeline_store import PipelineStore, SnapshotStore, iso, utcnow
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.pipeline import PipelineEngine


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "pipeline.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    Database.run_migrations(connection)
    return connection


def subscription(identifier="sub-1"):
    return {
        "id": identifier,
        "title": "测试剧集",
        "original_title": "Test Series",
        "tmdb_id": 100,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 2,
        "category": "剧集",
    }


def test_missing_episode_filter_and_candidate_confidence():
    missing = MissingEpisodeCalculator.calculate(
        aired={(1, 1), (1, 2), (1, 3), (2, 1)},
        present={(1, 2)},
        subscribed_seasons=[1],
        start_episode=2,
    )
    assert [(item.season, item.episode) for item in missing] == [(1, 3)]
    confident = CandidateMatcher.evaluate("测试剧集.S01E03.2160p.mkv", ["测试剧集"], 1, 3, "tv")
    ambiguous = CandidateMatcher.evaluate("测试剧集 第三季合集", ["测试剧集"], 1, 3, "tv")
    assert confident["high_confidence"] is True
    assert ambiguous["high_confidence"] is False
    season_range = CandidateMatcher.evaluate(
        "测试剧集.S01E01-E12.2160p", ["测试剧集"], 1, 8, "tv"
    )
    assert season_range["high_confidence"] is True


def test_multi_file_share_episode_name_matching_is_strict():
    assert EpisodeFileMatcher.score("/将夜/Season 01/S01E05.mkv", 1, 5) == 100
    assert EpisodeFileMatcher.score("/将夜/Season 01/01x05.mp4", 1, 5) == 95
    assert EpisodeFileMatcher.score("/将夜/第1季/第5集.mkv", 1, 5) == 95
    assert EpisodeFileMatcher.score("/将夜/Season 01/EP005.mkv", 1, 5) == 75
    assert EpisodeFileMatcher.score("/将夜/Season 01/005.mkv", 1, 5) == 50
    assert EpisodeFileMatcher.score("/将夜/Season 02/E05.mkv", 1, 5) == 0
    assert EpisodeFileMatcher.score("/将夜/S01E05-E06.mkv", 1, 5) == 0
    assert EpisodeFileMatcher.score("/将夜/S01E05-E06.mkv", 1, 6) == 0


def test_candidate_quality_respects_subscription_preferences():
    preferred = CandidateQuality.score(
        "测试剧集 S01E03 2160p Dolby Vision HEVC", "4K", "Dolby Vision,HEVC"
    )
    fallback = CandidateQuality.score(
        "测试剧集 S01E03 1080p SDR AVC", "4K", "Dolby Vision,HEVC"
    )
    assert preferred == {
        "resolution": "4K",
        "video_codec": "HEVC",
        "dynamic_range": "Dolby Vision",
        "quality_score": 218,
    }
    assert preferred["quality_score"] > fallback["quality_score"]


def test_library_snapshot_status_does_not_claim_untracked_tv_is_complete():
    present = {(1, 1), (1, 2)}
    assert library_snapshot_status("tv", present, None, False) == "in_library"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2)}, False) == "current_complete"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2), (1, 3)}, False) == "partial"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2), (1, 3)}, True) == "importing"
    assert library_snapshot_status("movie", set(), None, False) == "complete"


def test_snapshot_exposes_all_cached_episode_metadata(tmp_path):
    conn = database(tmp_path)
    snapshots = SnapshotStore(conn)
    snapshots.replace_tmdb_episodes(100, [
        {"season": 1, "episode": 1, "title": "已播出", "air_date": "2026-01-01", "aired": True},
        {"season": 1, "episode": 2, "title": "待播出", "air_date": "2026-08-01", "aired": False},
    ])
    rows = snapshots.cached_episodes(100)
    assert [(row["episode"], row["title"], bool(row["aired"])) for row in rows] == [
        (1, "已播出", True),
        (2, "待播出", False),
    ]


def test_pansou_uses_only_supported_post_contract_and_metadata():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body == {"kw": "将夜", "res": "merge", "src": "all", "cloud_types": ["115"], "refresh": False}
        return httpx.Response(200, json={
            "code": 0,
            "data": {"merged_by_type": {"115": [
                {"url": "https://115.com/s/abc", "note": "将夜 S01E01-E60", "source": "TG", "datetime": "2026-07-01", "work_title": "将夜"}
            ]}},
        })

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    hits = asyncio.run(engine.search("将夜"))
    assert [(hit.title, hit.link) for hit in hits] == [
        ("将夜 S01E01-E60", "https://115.com/s/abc")
    ]
    assert hits[0].source == "TG" and hits[0].published_at == "2026-07-01" and hits[0].work_title == "将夜"


def test_private_pansou_endpoint_bypasses_external_proxy():
    private = PansouSearchEngine(
        "http://172.17.0.1:805", "http://proxy.example:7890"
    )
    public = PansouSearchEngine(
        "https://pansou.example.com", "http://proxy.example:7890"
    )

    assert private.proxy is None
    assert public.proxy == "http://proxy.example:7890"


def test_pansou_link_check_uses_token_and_maps_response():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/check/links"
        assert request.headers["authorization"] == "Bearer test-token"
        assert json.loads(request.content) == {"items": [{"disk_type": "115", "url": "https://115.com/s/a", "password": "pass"}]}
        return httpx.Response(200, json={"data": [{
            "disk_type": "115", "url": "https://115.com/s/a", "state": "bad",
            "summary": "分享已失效", "checked_at": "2026-07-01T00:00:00+00:00",
            "expires_at": "2026-07-02T00:00:00+00:00", "cache_hit": True,
        }]})

    engine = PansouSearchEngine("http://pansou.test", token="test-token", transport=httpx.MockTransport(handler))
    checked = asyncio.run(engine.check_links([engine.split_share_link("https://115.com/s/a?password=pass")]))
    assert checked[0].state == "bad" and checked[0].cache_hit is True


def test_link_health_cache_and_bad_candidate_cannot_be_selected(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    candidate = store.replace_candidates(task["id"], [{"title": "资源", "url": "https://115.com/s/bad"}])[0]
    store.cache_link_health([{"url": candidate["url"], "state": "bad", "summary": "已失效", "checked_at": iso(), "expires_at": iso(utcnow() + timedelta(hours=1)), "cache_hit": True}])
    listed = store.candidates(task["id"])[0]
    assert listed["link_state"] == "bad" and listed["link_cache_hit"] is True
    with pytest.raises(ValueError):
        store.select_candidate(task["id"], candidate["id"], force=True)


def test_pansou_network_failure_is_distinct_from_empty_results():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    with pytest.raises(PansouSearchError):
        asyncio.run(engine.search("将夜"))


def test_irrelevant_candidates_are_removed_and_empty_task_is_requeued(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    store.transition(task["id"], TaskState.SEARCHING, "search", "搜索")
    store.replace_candidates(task["id"], [{
        "title": "完全无关的剧", "url": "https://115.com/s/wrong",
        "title_matched": False, "season_matched": True,
        "episode_matched": True, "high_confidence": False,
    }])
    store.transition(task["id"], TaskState.AWAITING_SELECTION, "search", "人工选择")
    result = store.sanitize_candidates()
    assert result == {"deleted": 1, "requeued": 1}
    assert store.candidates(task["id"]) == []
    assert store.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value


def test_task_dedup_transition_retry_and_lease_recovery(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, created = store.create_task(sub, 1, 3)
    duplicate, duplicate_created = store.create_task(sub, 1, 3)
    assert created is True and duplicate_created is False
    assert first["id"] == duplicate["id"]

    leased = store.acquire_next(lease_seconds=30)
    assert leased["id"] == first["id"]
    conn.execute(
        "UPDATE pipeline_task SET lease_until = ? WHERE id = ?",
        (iso(utcnow() - timedelta(seconds=1)), first["id"]),
    )
    conn.commit()
    assert store.recover_expired_leases() == 1

    store.transition(first["id"], TaskState.SEARCHING, "search", "搜索")
    store.fail(first["id"], "search", "no_result", "无结果", True, TaskState.PENDING_SEARCH)
    retried = store.retry(first["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["attempt_count"] == 1


def test_startup_recovers_future_leases_and_intermediate_states(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    searching, _ = store.create_task(sub, 1, 3)
    organizing, _ = store.create_task(sub, 1, 4)
    generating, _ = store.create_task(sub, 1, 5)
    future = iso(utcnow() + timedelta(hours=1))
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'searching', lease_until = ? WHERE id = ?",
            (future, searching["id"]),
        )
        conn.execute(
            "UPDATE pipeline_task SET state = 'organizing', lease_until = ? WHERE id = ?",
            (future, organizing["id"]),
        )
        conn.execute(
            "UPDATE pipeline_task SET state = 'generating_strm', lease_until = ? WHERE id = ?",
            (future, generating["id"]),
        )

    assert store.recover_expired_leases() == 3
    assert store.get_task(searching["id"])["state"] == TaskState.PENDING_SEARCH.value
    assert store.get_task(organizing["id"])["state"] == TaskState.PENDING_ORGANIZE.value
    assert store.get_task(generating["id"])["state"] == TaskState.PENDING_STRM.value
    assert all(store.get_task(item["id"])["lease_until"] is None for item in (searching, organizing, generating))
    assert store.events(searching["id"])[-1]["stage"] == "recovery"


def test_paused_subscription_blocks_search_but_not_later_stages(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    with conn:
        conn.execute("UPDATE subscription SET enabled = 0 WHERE id = ?", (sub["id"],))
    assert store.acquire_next() is None

    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'pending_strm', next_run_at = ? WHERE id = ?",
            (iso(), task["id"]),
        )
    assert store.acquire_next()["id"] == task["id"]


def test_search_retry_uses_bounded_backoff(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    store.transition(task["id"], TaskState.SEARCHING, "search", "搜索")
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store
    engine._schedule_search_retry(task, "暂无结果")
    retried = store.get_task(task["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["attempt_count"] == 1
    assert retried["next_run_at"] is not None
    assert "30 分钟后自动重试" in store.events(task["id"])[-1]["detail"]


def test_post_search_business_retry_is_bounded_and_resumes_stage(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'organizing', next_run_at = NULL WHERE id = ?",
            (task["id"],),
        )
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store

    for expected_attempt in range(1, 4):
        current = store.get_task(task["id"])
        if expected_attempt > 1:
            with conn:
                conn.execute(
                    "UPDATE pipeline_task SET state = 'organizing' WHERE id = ?", (task["id"],)
                )
            current = store.get_task(task["id"])
        engine._schedule_business_retry(current, "temporary network error")
        retried = store.get_task(task["id"])
        assert retried["state"] == TaskState.PENDING_ORGANIZE.value
        assert retried["attempt_count"] == expected_attempt
        assert retried["next_run_at"] is not None

    with conn:
        conn.execute("UPDATE pipeline_task SET state = 'organizing' WHERE id = ?", (task["id"],))
    engine._schedule_business_retry(store.get_task(task["id"]), "still unavailable")
    exhausted = store.get_task(task["id"])
    assert exhausted["state"] == TaskState.FAILED.value
    assert exhausted["failure_code"] == "automatic_retry_exhausted"
    assert exhausted["retryable"] is True


def test_candidate_store_sorts_by_quality_score(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    candidates = store.replace_candidates(task["id"], [
        {"title": "1080p AVC", "url": "https://115.com/s/low", "high_confidence": True, "quality_score": 20},
        {"title": "4K HEVC", "url": "https://115.com/s/high", "high_confidence": True, "resolution": "4K", "video_codec": "HEVC", "quality_score": 100},
    ])
    assert [item["title"] for item in candidates] == ["4K HEVC", "1080p AVC"]


def test_season_pack_transfer_is_shared_across_episode_tasks(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/season-pack?password=abcd"
    job_one = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    job_two = store.find_or_create_transfer(second["id"], url, "drive-1", "/115暂存")
    assert job_one["id"] == job_two["id"]
    assert {task["id"] for task in store.tasks_for_transfer(job_one["id"])} == {first["id"], second["id"]}


def test_invalid_season_pack_is_shared_without_another_transfer_attempt(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/expired-season-pack"
    failed = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    store.update_transfer(failed["id"], state="failed")
    conn.execute(
        "UPDATE pipeline_task SET state = 'failed', failure_code = 'share_invalid' WHERE id = ?",
        (first["id"],),
    )
    conn.commit()
    reused = store.find_or_create_transfer(second["id"], url, "drive-1", "/115暂存")
    assert reused["id"] == failed["id"]
    assert reused["state"] == "failed"
    assert store.known_invalid_resource(url) is True


def test_invalid_share_marker_survives_task_returning_to_search(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/permanently-invalid"
    transfer = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(transfer["id"], state="failed", failure_code="share_invalid")
    with conn:
        conn.execute("UPDATE pipeline_task SET state = 'pending_transfer' WHERE id = ?", (task["id"],))
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store
    engine._schedule_invalid_share_retry(store.get_task(task["id"]), "分享已失效")

    retried = store.get_task(task["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["next_run_at"] is not None
    assert store.known_invalid_resource(url) is True


def test_transient_failed_transfer_relinks_task_to_replacement_job(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/transient-season-pack"
    first = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(first["id"], state="failed")

    replacement = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    assert replacement["id"] != first["id"]
    assert [item["id"] for item in store.tasks_for_transfer(first["id"])] == []
    assert [item["id"] for item in store.tasks_for_transfer(replacement["id"])] == [task["id"]]

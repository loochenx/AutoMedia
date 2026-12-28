from job_fixtures import pipeline_double
from app.job_center.commands import JobCommands
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from current_pipeline import configured_store
from app.episode_store import EpisodeCache
import sqlite3
from pathlib import Path
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config import AppConfig
from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.delivery_reservation import ReservationRequest
from app.db import CloudDriveRepo, Database, StrmOrphanRepo, SubscriptionRepo
from app.domain import TaskState, resource_share_hash
from app.job_center import (
    JobCenter, JobReadModel, JobStore, _JobDeferred, _JobExecutionError,
)
from app.job_center.constants import (
    FUNCTIONS, LANE_KINDS, TELEGRAM_SYNC_MAX_ATTEMPTS, _json,
)
from app.job_center.operations import (
    GROUPS, OPERATIONS, OPERATIONS_BY_ID, SCHEDULABLE_IDS,
)
from app.job_center.center import _run_with_progress_timeout
from app.pipeline_store import iso, utcnow
from app.services.organizer import AutoOrganizer
from app.resource_catalog import ResourceCatalog
from app.services.pan115 import CloudFile
from app.services.pipeline import PipelineEngine
from app.services.season_alias import (
    AliasCandidate,
    AliasRuleStore,
    SeasonAliasStore,
    SiblingStore,
    alias_same_as,
)
from app.services.strm import build_strm_url, parse_redirect_url, verify_signature
from app.services.tmdb import TMDBCandidate


def database(tmp_path):
    connection = sqlite3.connect(
        tmp_path / "jobs.sqlite", check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    Database.run_migrations(connection)
    return connection


def test_job_cancellation_survives_failed_lease_cleanup(tmp_path, monkeypatch):
    connection = database(tmp_path)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace(config=AppConfig())), SimpleNamespace())
    job = {"id": "cancel-cleanup-fails", "state": "running"}
    monkeypatch.setattr(center.store, "acquire_for_lane", lambda lane: job)
    monkeypatch.setattr(center, "_execute", AsyncMock(side_effect=asyncio.CancelledError()))
    monkeypatch.setattr(center.store, "get", Mock(side_effect=sqlite3.OperationalError("locked")))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(center._worker())
    connection.close()


def test_telegram_sync_timeout_measures_stalled_progress_not_total_runtime(monkeypatch):
    async def scenario():
        loop = asyncio.get_running_loop()
        clock = 100.0
        monkeypatch.setattr(loop, "time", lambda: clock)
        seen = []

        async def progressing(report):
            nonlocal clock
            for count in range(3):
                clock += 2
                await asyncio.sleep(0)
                report(count)
            return "complete"

        async def stalled(_report):
            nonlocal clock
            clock += 5
            await asyncio.Event().wait()

        assert await _run_with_progress_timeout(progressing, seen.append, 3) == "complete"
        assert seen == [0, 1, 2]
        with pytest.raises(asyncio.TimeoutError):
            await _run_with_progress_timeout(stalled, seen.append, 3)

    asyncio.run(scenario())


def enqueue(store, target="all"):
    return store.enqueue(
        module="sync",
        kind="subscription_reconcile",
        title="Emby 媒体库同步",
        source="manual",
        target_type="media_library",
        target_id=target,
        priority=20,
        progress_total=4,
        progress_unit="阶段",
    )


def test_v14_job_deduplication_progress_and_events(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    first = enqueue(store)
    second = enqueue(store)
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert first["job"]["id"] == second["job"]["id"]

    acquired = store.acquire()
    assert acquired["state"] == "running"
    store.progress(acquired["id"], "fetch", "正在拉取", 2, 4)
    completed = store.finish(acquired["id"], "succeeded", "同步完成")
    assert completed["progress_current"] == 4
    assert [event["to_state"] for event in store.events(acquired["id"])] == [
        "queued", "running", "running", "succeeded",
    ]


def test_telegram_access_code_reconcile_job_is_deduplicated(tmp_path):
    connection = database(tmp_path)

    class Telegram:
        def access_code_reconcile_candidates(self):
            return {"originCount": 2, "messageCount": 1, "items": [{"telegramId": "1", "messageId": 2, "origins": []}]}

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    first = center.enqueue_telegram_access_code_reconcile()
    second = center.enqueue_telegram_access_code_reconcile()
    assert first["originCount"] == 2
    assert first["messageCount"] == 1
    assert second["deduplicated"] is True


def test_telegram_access_code_reconcile_handler_records_summary(tmp_path):
    connection = database(tmp_path)

    class Telegram:
        def access_code_reconcile_candidates(self):
            return {"originCount": 1, "messageCount": 1, "items": [{"telegramId": "1", "messageId": 2, "origins": []}]}

        async def process_access_code_reconcile(self, items, cursor, checkpoint, cancel_check=None):
            checkpoint(1, {"processed": 1, "corrected": 1, "cleared": 0, "review": 0, "unavailable": 0, "failed": 0})
            return {"state": "completed", "cursor": 1, "processed": 1, "corrected": 1,
                    "cleared": 0, "review": 0, "unavailable": 0, "failed": 0}

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    job_id = center.enqueue_telegram_access_code_reconcile()["jobId"]
    job = center.store.get(job_id)
    asyncio.run(center._telegram_access_code_reconcile(job))
    stored = center.store.get(job_id)
    assert stored["progress_current"] == 1
    assert "修正 1 个" in center.store.events(job_id)[-1]["detail"]


def test_job_lease_recovery_safe_cancel_retry_and_retention(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    running = enqueue(store, "recover")["job"]
    store.acquire()
    assert store.recover() == 1
    assert store.get(running["id"])["state"] == "queued"

    acquired = store.acquire()
    requested = store.request_cancel(acquired["id"])
    assert requested["cancel_requested"] == 1
    assert requested["state"] == "running"
    store.finish(acquired["id"], "cancelled", "安全停止")

    failed = enqueue(store, "failed")["job"]
    store.finish(failed["id"], "failed", "失败", failure_code="test")
    assert store.retry(failed["id"])["state"] == "queued"

    old = enqueue(store, "old")["job"]
    store.finish(old["id"], "succeeded", "完成")
    with connection:
        connection.execute(
            "UPDATE job_run SET completed_at = ? WHERE id = ?",
            (iso(utcnow() - timedelta(days=31)), old["id"]),
        )
    assert store.prune() == 1
    with pytest.raises(KeyError):
        store.get(old["id"])


def test_retry_rejects_active_job_with_same_dedupe_key(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    failed = enqueue(store, "same-target")["job"]
    store.finish(failed["id"], "failed", "失败")
    active = enqueue(store, "same-target")["job"]

    with pytest.raises(ValueError, match="同类作业已在运行或排队"):
        store.retry(failed["id"])

    assert store.get(failed["id"])["state"] == "failed"
    assert store.get(active["id"])["state"] == "queued"
    connection.close()


def test_job_retention_is_configurable_and_pruning_is_throttled(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)

    def aged(name, days):
        job = enqueue(store, name)["job"]
        store.finish(job["id"], "succeeded", "完成")
        with connection:
            connection.execute(
                "UPDATE job_run SET completed_at = ? WHERE id = ?",
                (iso(utcnow() - timedelta(days=days)), job["id"]),
            )
        return job["id"]

    old_job, fresh, ancient = aged("十一天前", 11), aged("九天前", 9), aged("一年前", 400)
    # 「永久保留」存的是 0，它必须什么都不删——包括早就过了默认 30 天的那条。
    assert store.prune(0) == 0
    store.get(ancient)

    assert store.prune(10) == 2
    store.get(fresh)
    for job_id in (old_job, ancient):
        with pytest.raises(KeyError):
            store.get(job_id)

    # 这段挂在 worker 的空闲分支上，三条 lane 同时空闲是常态——不节流就是每秒
    # 三个写事务去删零行。三条 lane 共用一个时间戳，五分钟里只跑一次。
    center = _cleanup_center(connection, None)
    calls = []
    center.store = SimpleNamespace(prune=lambda days: calls.append(days))
    center._prune_if_due()
    center._prune_if_due()
    assert calls == [30]
    center._pruned_at -= center.PRUNE_INTERVAL_SECONDS
    center._prune_if_due()
    assert calls == [30, 30]


def test_clear_completed_removes_jobs_and_hides_media_history(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "clear-media-sub", "title": "清理测试剧", "tmdb_id": 91001,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline_store = configured_store(connection)
    media_task, _ = pipeline_store.create_task(subscription, 1, 1)
    pipeline_store.set_fields(media_task["id"], state="completed")
    with connection:
        connection.execute(
            "UPDATE pipeline_task SET completed_at = ? WHERE id = ?",
            (iso(), media_task["id"]),
        )

    store = JobStore(connection)
    succeeded = enqueue(store, "clear-succeeded")["job"]
    store.finish(succeeded["id"], "succeeded", "完成")
    cancelled = enqueue(store, "clear-cancelled")["job"]
    store.finish(cancelled["id"], "cancelled", "已取消")
    failed = enqueue(store, "clear-failed")["job"]
    store.finish(failed["id"], "failed", "失败", failure_code="test")
    queued = enqueue(store, "clear-queued")["job"]

    result = store.clear_completed()
    assert result["deletedJobs"] == 2
    assert result["hiddenMediaTasks"] == 1
    for job_id in (succeeded["id"], cancelled["id"]):
        with pytest.raises(KeyError):
            store.get(job_id)
        assert connection.execute(
            "SELECT COUNT(*) FROM job_event WHERE job_id = ?", (job_id,)
        ).fetchone()[0] == 0
    assert store.get(failed["id"])["state"] == "failed"
    assert store.get(queued["id"])["state"] == "queued"
    assert pipeline_store.get_task(media_task["id"])["state"] == "completed"

    read_model = JobReadModel(connection, store, tasks=pipeline_store)
    assert not read_model.list(module="media")["items"]
    assert store.clear_completed()["hiddenMediaTasks"] == 0

    fresh_task, _ = pipeline_store.create_task(subscription, 1, 2)
    pipeline_store.set_fields(fresh_task["id"], state="completed")
    with connection:
        connection.execute(
            "UPDATE pipeline_task SET completed_at = ? WHERE id = ?",
            (iso(), fresh_task["id"]),
        )
    assert [item["id"] for item in read_model.list(module="media")["items"]] == [
        f"media:{fresh_task['id']}"
    ]
    fresh_result = store.clear_completed()
    assert fresh_result["deletedJobs"] == 0
    assert fresh_result["hiddenMediaTasks"] == 1
    assert store.clear_completed()["hiddenMediaTasks"] == 0
    assert pipeline_store.get_task(fresh_task["id"])["state"] == "completed"


def test_completed_history_cleanup_ignores_tasks_hidden_by_subscription_reset(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "reset-media-history", "title": "清理订阅历史后核对计数", "tmdb_id": 91047,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1, "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline_store = configured_store(connection)
    hidden, _ = pipeline_store.create_task(subscription, 1, 1)
    pipeline_store.cancel(hidden["id"])
    pipeline_store.clear_subscription_history(subscription["id"])
    before = pipeline_store.get_task(hidden["id"])
    assert before["history_hidden_at"]

    store = JobStore(connection)
    read_model = JobReadModel(connection, store, tasks=pipeline_store)
    assert read_model.summary()["clearableCount"] == 0
    assert read_model.list(module="media")["items"] == []

    visible, _ = pipeline_store.create_task(subscription, 1, 2)
    pipeline_store.set_fields(visible["id"], state="completed")
    job = enqueue(store, "clear-after-sub-reset")["job"]
    store.finish(job["id"], "succeeded", "完成")
    assert read_model.summary()["clearableCount"] == 2
    first = store.clear_completed()
    assert (first["deletedJobs"], first["hiddenMediaTasks"]) == (1, 1)
    second = store.clear_completed()
    assert (second["deletedJobs"], second["hiddenMediaTasks"]) == (0, 0)
    assert read_model.summary()["clearableCount"] == 0
    assert pipeline_store.get_task(hidden["id"]) == before
    assert pipeline_store.get_task(visible["id"])["state"] == "completed"
    connection.close()


def test_concurrent_history_clears_only_count_each_job_and_episode_once(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "concurrent-media", "title": "同时清理测试", "tmdb_id": 91041,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1, "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline_store = configured_store(connection)
    task, _ = pipeline_store.create_task(subscription, 1, 1)
    pipeline_store.set_fields(task["id"], state="completed")
    store = JobStore(connection)
    job = enqueue(store, "concurrent-clear")["job"]
    store.finish(job["id"], "succeeded", "完成")
    barrier = Barrier(2)

    def clear_once(_):
        conn = sqlite3.connect(tmp_path / "jobs.sqlite", timeout=2)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            barrier.wait(timeout=2)
            result = JobStore(conn).clear_completed()
            return result["deletedJobs"], result["hiddenMediaTasks"]
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(clear_once, range(2))) == [(0, 0), (1, 1)]
    assert pipeline_store.get_task(task["id"])["state"] == "completed"
    connection.close()


def test_clear_failed_removes_only_failed_jobs_and_spares_media(tmp_path):
    """失败记录没有任何自动清理途径，只能靠这个入口；媒体任务不在射程内。"""

    connection = database(tmp_path)
    subscription = {
        "id": "clear-failed-sub", "title": "清理测试剧", "tmdb_id": 91002,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline_store = configured_store(connection)
    media_task, _ = pipeline_store.create_task(subscription, 1, 1)
    pipeline_store.set_fields(media_task["id"], state="failed")

    store = JobStore(connection)
    failed = enqueue(store, "failed-one")["job"]
    store.finish(failed["id"], "failed", "readtimeout", failure_code="readtimeout")
    also_failed = enqueue(store, "failed-two")["job"]
    store.finish(also_failed["id"], "failed", "connecterror", failure_code="connecterror")
    succeeded = enqueue(store, "kept-succeeded")["job"]
    store.finish(succeeded["id"], "succeeded", "完成")
    queued = enqueue(store, "kept-queued")["job"]

    read_model = JobReadModel(connection, store, tasks=pipeline_store)
    assert read_model.summary()["clearableFailedCount"] == 3

    assert JobCommands(read_model.conn, read_model.tasks, read_model.store, read_model).clear_failed() == {"deletedJobs": 2, "hiddenMediaTasks": 1}

    for job_id in (failed["id"], also_failed["id"]):
        with pytest.raises(KeyError):
            store.get(job_id)
        assert connection.execute(
            "SELECT COUNT(*) FROM job_event WHERE job_id = ?", (job_id,)
        ).fetchone()[0] == 0
    assert store.get(succeeded["id"])["state"] == "succeeded"
    assert store.get(queued["id"])["state"] == "queued"
    # The episode remains retryable business history, but leaves the task center.
    assert pipeline_store.get_task(media_task["id"])["state"] == "failed"
    assert not read_model.list(states=["failed"])["items"]
    assert read_model.summary()["clearableFailedCount"] == 0
    assert JobCommands(read_model.conn, read_model.tasks, read_model.store, read_model).clear_failed()["deletedJobs"] == 0


def test_clear_failed_media_preserves_facts_and_reappears_after_retry(tmp_path):
    connection, pipeline, jobs, read = _notification_fixture(tmp_path)
    subscription = SubscriptionRepo(connection).fetch_all()[0]
    task, _ = pipeline.create_task(subscription, 1, 9)
    pipeline.set_fields(task["id"], state="failed", retryable=True,
                        failure_stage="search", failure_code="test", failure_detail="重试可恢复")
    before = pipeline.get_task(task["id"])
    events = [dict(row) for row in connection.execute(
        "SELECT * FROM pipeline_event WHERE task_id=?", (task["id"],))]
    assert read.notifications()["unread"] == 1
    read_before = read.notifications()["readBefore"]
    assert read.summary()["clearableFailedCount"] == 1

    assert jobs.clear_failed() == {"deletedJobs": 0, "hiddenMediaTasks": 1}
    assert pipeline.get_task(task["id"]) == before
    assert [dict(row) for row in connection.execute(
        "SELECT * FROM pipeline_event WHERE task_id=?", (task["id"],))] == events
    assert pipeline.list_tasks(subscription_id=subscription["id"])[0]["id"] == task["id"]
    assert read.detail(f"media:{task['id']}")["canRetry"] is True
    assert not read.list(states=["failed"])["items"]
    assert read.summary()["clearableFailedCount"] == read.summary()["attentionCount"] == 0
    assert read.notifications()["unread"] == 0
    assert JobCommands(read.conn, read.tasks, read.store, read).mark_notifications_read()["readBefore"] == read_before
    assert jobs.clear_failed() == {"deletedJobs": 0, "hiddenMediaTasks": 0}

    pipeline.retry(task["id"])
    assert read.list(module="media")["items"][0]["id"] == f"media:{task['id']}"
    pipeline.set_fields(task["id"], state="failed", retryable=True, failure_code="new_failure")
    assert read.summary()["clearableFailedCount"] == 1
    assert read.notifications()["unread"] == 1
    assert jobs.clear_failed()["hiddenMediaTasks"] == 1


def test_clear_failed_does_not_hide_active_or_waiting_media(tmp_path):
    connection, pipeline, jobs, read = _notification_fixture(tmp_path)
    subscription = SubscriptionRepo(connection).fetch_all()[0]
    tasks = []
    for episode, state in enumerate(["awaiting_selection", "waiting_resource", "transferring", "pending_delivery"], 1):
        task, _ = pipeline.create_task(subscription, 1, episode)
        pipeline.set_fields(task["id"], state=state)
        tasks.append(task["id"])
    pipeline.set_fields(tasks[-1], completion_policy="asset_delivery_v1",
                        delivery_hold_reason="delivery_maintenance_hold")
    before = {identifier: pipeline.get_task(identifier) for identifier in tasks}
    assert jobs.clear_failed() == {"deletedJobs": 0, "hiddenMediaTasks": 0}
    assert {item["id"] for item in read.list(module="media")["items"]} == {f"media:{t}" for t in tasks}
    assert all(pipeline.get_task(identifier) == before[identifier] for identifier in tasks)


def test_clear_failed_rolls_back_job_cleanup_if_media_dismissal_fails(tmp_path):
    connection, pipeline, jobs, read = _notification_fixture(tmp_path)
    task, _ = pipeline.create_task(SubscriptionRepo(connection).fetch_all()[0], 1, 1)
    pipeline.set_fields(task["id"], state="failed")
    job = enqueue(jobs, "clear-atomic")["job"]
    jobs.finish(job["id"], "failed", "失败")
    with connection:
        connection.execute("""CREATE TRIGGER reject_dismissal BEFORE INSERT ON job_center_media_dismissal
                              BEGIN SELECT RAISE(ABORT, 'test'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test"):
        JobCommands(read.conn, read.tasks, read.store, read).clear_failed()
    assert jobs.get(job["id"])["state"] == "failed"
    assert read.summary()["clearableFailedCount"] == 2
    assert connection.execute("SELECT COUNT(*) FROM job_center_media_dismissal").fetchone()[0] == 0


def _notification_fixture(tmp_path):
    connection = database(tmp_path)
    SubscriptionRepo(connection).add({
        "id": "bell-sub", "title": "铃铛测试剧", "tmdb_id": 91003,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    })
    pipeline_store = configured_store(connection)
    store = JobStore(connection)
    read = JobReadModel(connection, store, tasks=pipeline_store)
    return connection, pipeline_store, store, read


def test_the_bell_counts_what_failed_since_you_last_looked(tmp_path):
    """未读是一条水位线，不是一个「失败总数」——看过就不该再响。"""

    connection, pipeline_store, store, read = _notification_fixture(tmp_path)
    first = enqueue(store, "bell-one")["job"]
    store.finish(first["id"], "failed", "readtimeout", failure_code="readtimeout")
    second = enqueue(store, "bell-two")["job"]
    store.finish(second["id"], "failed", "connecterror", failure_code="connecterror")
    fine = enqueue(store, "bell-fine")["job"]
    store.finish(fine["id"], "succeeded", "完成")
    subscription = SubscriptionRepo(connection).fetch_all()[0]
    episode, _ = pipeline_store.create_task(subscription, 1, 7)
    pipeline_store.set_fields(episode["id"], state="failed")

    before = read.notifications()
    assert before["unread"] == 3
    # 成功的那条不该进来：铃铛说的是「出事了」，不是「跑过了」。
    assert {item["id"] for item in before["items"]} == {
        f"job:{first['id']}", f"job:{second['id']}", f"media:{episode['id']}"
    }
    assert all(item["unread"] for item in before["items"])

    JobCommands(read.conn, read.tasks, read.store, read).mark_notifications_read()
    after = read.notifications()
    assert after["unread"] == 0
    # 标已读不是删除：条目还在，只是不再是新的。
    assert len(after["items"]) == 3
    assert not any(item["unread"] for item in after["items"])

    later = enqueue(store, "bell-three")["job"]
    store.finish(later["id"], "failed", "又坏了", failure_code="readtimeout")
    assert read.notifications()["unread"] == 1


def test_marking_read_stops_at_the_newest_thing_it_had_to_show(tmp_path):
    """水位推到清单里最新那条，不是推到 now()。

    两者的差别就是「点下按钮到页面收到回包」这一小段时间。推到 now()，
    这段时间里新失败的那条从没在任何人眼前出现过，却已经算读过了。
    """

    connection, _pipeline_store, store, read = _notification_fixture(tmp_path)
    seen = enqueue(store, "bell-seen")["job"]
    store.finish(seen["id"], "failed", "看见了", failure_code="readtimeout")
    newest = store.get(seen["id"])["updated_at"]

    assert JobCommands(read.conn, read.tasks, read.store, read).mark_notifications_read()["readBefore"] == newest

    # 水位与 now() 之间的那一瞬：这条失败发生在点击之后，必须还是未读。
    missed = enqueue(store, "bell-missed")["job"]
    store.finish(missed["id"], "failed", "错过了", failure_code="readtimeout")
    with connection:
        connection.execute(
            "UPDATE job_run SET updated_at = ? WHERE id = ?",
            (
                iso(datetime.fromisoformat(newest) + timedelta(milliseconds=1)),
                missed["id"],
            ),
        )
    assert read.notifications()["unread"] == 1


def test_clear_notifications_covers_all_pages_and_retains_failed_jobs_and_tasks(tmp_path):
    connection, pipeline_store, store, read = _notification_fixture(tmp_path)
    subscription = SubscriptionRepo(connection).fetch_all()[0]
    episode, _ = pipeline_store.create_task(subscription, 1, 7)
    pipeline_store.set_fields(episode["id"], state="failed")
    jobs = [enqueue(store, f"bell-clear-{index}")["job"] for index in range(21)]
    for job in jobs:
        store.finish(job["id"], "failed", "检索失败", failure_code="readtimeout")
    commands = JobCommands(connection, pipeline_store, store, read)
    commands.mark_notifications_read()
    assert len(read.notifications()["items"]) == 20
    assert commands.clear_notifications()["unread"] == 0
    assert read.notifications()["items"] == []
    assert len(read.list(states=["failed"])["items"]) == 22
    assert store.events(jobs[0]["id"])[-1]["to_state"] == "failed"
    assert pipeline_store.get_task(episode["id"])["state"] == "failed"

    later = enqueue(store, "bell-after-clear")["job"]
    store.finish(later["id"], "failed", "新失败", failure_code="readtimeout")
    assert [item["id"] for item in read.notifications()["items"]] == [f"job:{later['id']}"]
    assert read.notifications()["unread"] == 1
    connection.close()


def test_the_watermark_never_slides_back(tmp_path):
    """没有新失败时再标一次已读，水位不动——也不该把它拉回到更早的时刻。"""

    connection, _pipeline_store, store, read = _notification_fixture(tmp_path)
    failed = enqueue(store, "bell-still")["job"]
    store.finish(failed["id"], "failed", "坏了", failure_code="readtimeout")
    settled = JobCommands(read.conn, read.tasks, read.store, read).mark_notifications_read()["readBefore"]

    JobCommands(read.conn, read.tasks, read.store, read).clear_failed()
    # 一条失败都不剩，MAX(updated_at) 是 NULL，水位保持在原处。
    assert JobCommands(read.conn, read.tasks, read.store, read).mark_notifications_read()["readBefore"] == settled
    assert read.notifications() == {
        "unread": 0, "readBefore": settled, "items": []
    }


def test_function_mapping_groups_pipeline_stages_and_system_jobs(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    read_model = JobReadModel(connection, store)

    expected = {
        "pending_search": "search",
        "searching": "search",
        "waiting_resource": "search",
        "awaiting_selection": "search",
        "pending_transfer": "transfer",
        "transferring": "transfer",
        "pending_organize": "organize",
        "organizing": "organize",
        "pending_strm": "strm",
        "generating_strm": "strm",
        "pending_delivery": "delivery",
        "awaiting_delivery": "delivery",
        "completed": "delivery",
    }
    for state, function in expected.items():
        task = {"id": f"map-{state}", "state": state}
        assert read_model.pipeline_function(task) == function
    assert read_model.pipeline_function({
        "id": "map-failed", "state": "failed", "failure_stage": "organize",
    }) == "organize"
    assert read_model.pipeline_function({
        "id": "map-cancelled", "state": "cancelled", "last_event_stage": "transfer",
    }) == "transfer"

    resource = store.enqueue(
        module="resources", kind="pansou_search", title="PanSou 检索",
        source="subscription", target_type="task", target_id="map-resource",
    )["job"]
    search_items = read_model.list(function="search")["items"]
    assert any(item["id"] == f"job:{resource['id']}" for item in search_items)
    assert all(item["function"] == "search" for item in search_items)
    assert read_model.summary()["functions"]["search"]["queued"] >= 1


def test_recent_index_defer_and_legacy_replacement_preserve_history(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    legacy = store.enqueue(
        module="sync", kind="telegram_recent_index", title="旧导入", source="manual",
        target_type="telegram_channel", target_id="enabled", mode="recent_30d",
        metadata={"sinceAt": "2026-01-01T00:00:00+00:00"},
    )["job"]
    active = store.acquire()
    deferred = store.defer(active["id"], "index", "安全分页继续", iso(utcnow() + timedelta(seconds=2)))
    assert deferred["state"] == "queued"
    assert store.supersede_legacy_recent_indexes("v2") == 1
    retired = store.get(legacy["id"])
    assert retired["state"] == "cancelled"
    assert retired["stage"] == "superseded"
    assert store.events(legacy["id"])[-1]["stage"] == "superseded"


def test_job_center_start_replaces_legacy_recent_index_and_queues_clean_run(tmp_path):
    connection = database(tmp_path)

    async def scenario():
        center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
        legacy = center.store.enqueue(
            module="sync", kind="telegram_recent_index", title="旧导入", source="manual",
            target_type="telegram_channel", target_id="enabled", mode="recent_30d",
            metadata={"sinceAt": "2026-01-01T00:00:00+00:00"},
        )["job"]
        center.start()
        assert center.store.get(legacy["id"])["state"] == "cancelled"
        replacement = connection.execute(
            """SELECT metadata_json, source FROM job_run
               WHERE kind = 'telegram_recent_index' AND id != ?""",
            (legacy["id"],),
        ).fetchone()
        assert replacement["source"] == "migration"
        assert '"extractorVersion": "v2"' in replacement["metadata_json"]
        await center.stop()

    asyncio.run(scenario())


def test_job_center_replaces_latest_completed_legacy_index_once(tmp_path):
    connection = database(tmp_path)

    async def scenario():
        center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
        legacy = center.store.enqueue(
            module="sync", kind="telegram_recent_index", title="旧结果", source="manual",
            target_type="telegram_channel", target_id="enabled", mode="recent_30d",
        )["job"]
        center.store.finish(legacy["id"], "succeeded", "旧规则完成")
        center.start()
        assert center.store.get(legacy["id"])["stage"] == "superseded"
        replacements = connection.execute(
            """SELECT COUNT(*) FROM job_run
               WHERE kind = 'telegram_recent_index' AND source = 'migration'"""
        ).fetchone()[0]
        assert replacements == 1
        await center.stop()

    asyncio.run(scenario())


def test_recent_index_temporary_error_uses_retry_state(tmp_path):
    connection = database(tmp_path)

    class Telegram:
        def prepare_recent_index(self, *_args):
            return {}

        async def process_recent_index_chunk(self, *_args, **_kwargs):
            return {
                "state": "waiting_retry",
                "processedCount": 100,
                "resourceCount": 0,
                "uniqueResourceCount": 0,
                "nextRunAt": iso(utcnow() + timedelta(seconds=30)),
                "channels": [],
            }

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    job_id = center.enqueue_telegram_recent_index()["jobId"]

    async def scenario():
        acquired = center.store.acquire()
        with pytest.raises(Exception) as deferred:
            await center._telegram_recent_index(acquired)
        assert type(deferred.value).__name__ == "_JobDeferred"

    asyncio.run(scenario())
    job = center.store.get(job_id)
    assert job["state"] == "waiting_retry"
    assert job["failure_code"] == "telegram_temporary_error"


def test_recent_index_never_reschedules_itself_into_the_past(tmp_path):
    connection = database(tmp_path)
    stale = iso(utcnow() - timedelta(minutes=20))

    class Telegram:
        def prepare_recent_index(self, *_args):
            return {}

        async def process_recent_index_chunk(self, *_args, **_kwargs):
            return {
                "state": "running",
                "processedCount": 17370,
                "resourceCount": 0,
                "uniqueResourceCount": 0,
                "channels": [{"id": "abandoned", "title": "LEO", "nextRunAt": stale}],
            }

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    job_id = center.enqueue_telegram_recent_index()["jobId"]

    async def scenario():
        acquired = center.store.acquire()
        with pytest.raises(_JobDeferred):
            await center._telegram_recent_index(acquired)

    asyncio.run(scenario())
    job = center.store.get(job_id)
    assert job["state"] == "queued"
    # A channel nobody can advance keeps a stale timestamp forever.  Deferring
    # to it would make the job instantly re-leasable, and it would spin: the
    # loop ran hundreds of times a second and starved the pipeline worker.
    assert datetime.fromisoformat(job["next_run_at"]) > utcnow()


def test_waiting_for_a_resource_is_not_waiting_for_a_person(tmp_path):
    """「等待资源」和「待人工选源」曾经共用一个状态，界面上都叫「等待人工」。

    可 ``waiting_resource`` 的意思是资源库一条候选都没匹配上，卡片能给的只有
    取消和查看订阅——催的是一件人做不了的事。资源一旦入库并完成分类，
    ``wake_waiting_resources`` 自己会把它叫醒，没有人需要为它做什么。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-waiting-resource", "title": "缺资源的剧", "tmdb_id": 10002,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    parked, _ = pipeline.create_task(subscription, 1, 7)
    pipeline.transition(parked["id"], TaskState.SEARCHING, "search", "检索")
    pipeline.transition(
        parked["id"], TaskState.WAITING_RESOURCE, "search", "资源库暂无覆盖本集的资源",
    )
    chooser, _ = pipeline.create_task(subscription, 1, 8)
    pipeline.transition(chooser["id"], TaskState.SEARCHING, "search", "检索")
    pipeline.transition(
        chooser["id"], TaskState.AWAITING_SELECTION, "search", "等待人工",
    )
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)

    items = {row["domainTaskId"]: row for row in read.list(module="media")["items"]}
    assert items[parked["id"]]["state"] == "waiting_resource"
    assert items[chooser["id"]]["state"] == "waiting_user"
    # 两条都没有人工选源可点，但只有一条是真的在等人。
    assert items[parked["id"]]["canSelectCandidate"] is False
    assert read.detail(f"media:{parked['id']}")["state"] == "waiting_resource"

    # 首页的「需要处理」只数真正需要人动手的：等待资源不进这个数。
    summary = read.summary()
    assert summary["modules"]["media"]["waitingResource"] == 1
    assert summary["modules"]["media"]["waitingUser"] == 1
    assert summary["attentionCount"] == 1

    # 状态筛选要认得这个新值，否则「等待资源」这一档在接口上不存在。
    only = read.list(module="media", state="waiting_resource")["items"]
    assert [row["domainTaskId"] for row in only] == [parked["id"]]


def test_media_pipeline_is_adapted_without_copying(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-job-media",
        "title": "统一任务剧集",
        "tmdb_id": 10001,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 1, 2)
    pipeline.transition(task["id"], TaskState.SEARCHING, "search", "检索")
    pipeline.transition(
        task["id"], TaskState.AWAITING_SELECTION, "search", "等待人工"
    )
    services = SimpleNamespace(store=pipeline)
    jobs = JobStore(connection)
    read = JobReadModel(connection, jobs, tasks=services.store)

    result = read.list(module="media")
    item = next(row for row in result["items"] if row["domainTaskId"] == task["id"])
    assert item["id"] == f"media:{task['id']}"
    assert item["state"] == "waiting_user"
    assert connection.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0
    detail = read.detail(item["id"])
    assert detail["events"][-1]["toState"] == "awaiting_selection"
    # 任务详情页的「人工选源」按钮读这个标志，规则与订阅分集的 canSelectCandidate 一致。
    assert detail["canSelectCandidate"] is True
    pipeline.transition(task["id"], TaskState.PENDING_TRANSFER, "transfer", "已选源")
    assert read.detail(item["id"])["canSelectCandidate"] is False


def test_compact_failure_projection_keeps_raw_task_and_events(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-compact-failure", "title": "文案测试", "tmdb_id": 10006,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 1, 8)
    pipeline.transition(task["id"], TaskState.SEARCHING, "search", "检索")
    reason = "转存完成后，未找到与本任务季集明确匹配的视频文件：S01E08，请核对分享包。"
    pipeline.fail(task["id"], "transfer", "file_not_matched", reason, True, TaskState.PENDING_SEARCH)
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)

    detail = read.detail(f"media:{task['id']}")
    listed = read.list(module="media")["items"][0]
    assert listed["error"] == detail["error"] == {
        "code": "file_not_matched", "message": "未匹配到本集视频，请核对文件或换源。",
    }
    assert pipeline.get_task(task["id"])["failure_detail"] == reason
    assert pipeline.events(task["id"])[-1]["detail"] == reason
    connection.close()


def test_held_delivery_renders_as_recoverable_attention(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-held-delivery", "title": "暂停交付剧", "tmdb_id": 10003,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 1, 1)
    with connection:
        connection.execute(
            """UPDATE pipeline_task SET completion_policy='asset_delivery_v1',
               delivery_hold_reason=?, delivery_held_at=? WHERE id=?""",
            ("交付已暂停，维护完成后可恢复", "2026-10-18T10:00:00+00:00", task["id"]),
        )
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)

    item = read.detail(f"media:{task['id']}")

    assert item["state"] == "waiting_user"
    assert item["stateLabel"] == "交付暂停"
    assert item["canRetry"] is True
    assert item["canCancel"] is False
    assert item["deliveryHeld"] is True
    assert item["error"]["message"] == "交付已暂停，维护完成后可恢复"
    assert read.summary()["modules"]["media"]["waitingUser"] == 1


def test_historical_uncertain_reservation_hides_retry_in_list_and_detail(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-historical-uncertain", "title": "历史不确定任务",
        "tmdb_id": 10005, "season": None, "kind": "movie",
        "enabled": True, "start_episode": 1, "category": "电影",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 0, 0)
    now = datetime.now(timezone.utc)
    with connection:
        connection.execute(
            """INSERT INTO asset_root
               (id,path,marker_sha256,device,inode,binding_version,health,
                registered_at,updated_at)
               VALUES ('job-root','/media',?,1,2,1,'healthy',?,?)""",
            ("a" * 64, now.isoformat(), now.isoformat()),
        )
        connection.execute(
            """UPDATE pipeline_task SET state='pending_transfer',
                   completion_policy='asset_delivery_v1' WHERE id=?""",
            (task["id"],),
        )
    DeliveryReservationService(connection).reserve(ReservationRequest(
        task_id=task["id"], root_id="job-root", binding_version=1,
        drive_id="drive-a", media_kind="movie", tmdb_id=10005,
        season=None, episode=None,
        source_sha256=resource_share_hash("https://115cdn.com/s/history"),
    ))
    with connection:
        connection.execute(
            """UPDATE pipeline_task SET state='failed',failure_stage='transfer',
                   failure_code='provider_unconfirmed',retryable=1
               WHERE id=?""",
            (task["id"],),
        )
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)

    listed = next(
        item for item in read.list(module="media")["items"]
        if item["domainTaskId"] == task["id"]
    )
    detail = read.detail(f"media:{task['id']}")

    assert listed["canRetry"] is False
    assert detail["canRetry"] is False
    from app.job_center.decision_inbox import decision_page

    assert JobStore(connection).clear_failed()["hiddenMediaTasks"] == 0
    decision = decision_page(connection, "", "resources", 1, None, decision_id=detail["id"])
    assert not decision["items"]
    assert detail["watchReason"] == "record"
    assert read.summary()["watchFunctions"]["transfer"] == 1
    assert read.list(disposition="watch")["items"][0]["id"] == detail["id"]
    assert not read.list(disposition="human")["items"]


def test_unknown_policy_hold_hides_candidate_selection_and_machine_code(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-unknown-held", "title": "未知策略暂停剧", "tmdb_id": 10004,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 1, 1)
    pipeline.transition(task["id"], TaskState.SEARCHING, "search", "检索")
    pipeline.transition(task["id"], TaskState.AWAITING_SELECTION, "search", "等待选源")
    with connection:
        connection.execute(
            """UPDATE pipeline_task SET completion_policy='future_delivery_policy',
               delivery_hold_reason=? WHERE id=?""",
            ("delivery_configuration_changed", task["id"]),
        )
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)

    item = read.detail(f"media:{task['id']}")

    assert item["state"] == "waiting_user"
    assert item["deliveryHeld"] is True
    assert item["canRetry"] is True
    assert item["canCancel"] is False
    assert item["canSelectCandidate"] is False
    assert item["error"] == {
        "code": "delivery_configuration_changed",
        "message": "交付配置已变，待核对",
    }


def test_parent_relations_are_split_into_blocking_and_related(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    job = enqueue(store, "relations")["job"]
    store.relate(job["id"], "resource_fetch", "fetch-1", "blocking", "标题查询")
    store.relate(job["id"], "pipeline_task", "task-1", "related", "S01E01")
    read = JobReadModel(connection, store, tasks=configured_store(connection))
    detail = read.detail(f"job:{job['id']}")
    assert detail["children"][0]["id"] == "fetch-1"
    assert detail["relatedTasks"][0]["id"] == "task-1"


def test_job_tracker_batch_preserves_order_deduplicates_and_reports_missing(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    first = enqueue(store, "track-first")["job"]
    second = enqueue(store, "track-second")["job"]
    read = JobReadModel(connection, store, tasks=configured_store(connection))

    result = read.track([
        f"job:{second['id']}",
        f"job:{first['id']}",
        f"job:{second['id']}",
        "media:missing",
        "unsupported",
    ])

    assert [item["id"] for item in result["items"]] == [
        f"job:{second['id']}",
        f"job:{first['id']}",
    ]
    assert result["missingIds"] == ["media:missing", "unsupported"]
    assert "events" not in result["items"][0]
    with pytest.raises(ValueError, match="20"):
        read.track([f"media:{index}" for index in range(21)])




def test_reconcile_parent_finishes_after_linking_nonblocking_media_tasks(tmp_path):
    connection = database(tmp_path)
    subscription = {
        "id": "sub-parent",
        "title": "父作业剧集",
        "tmdb_id": 30001,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    pipeline_store = configured_store(connection)

    class FakePipeline:
        def __init__(self):
            self.subscription_repo = repo
            self.store = pipeline_store
            self.config = AppConfig()
            self.snapshots = SimpleNamespace(require_current=lambda: None)

        async def reconcile_subscription(self, item, *, force=False):
            task, created = pipeline_store.create_task(item, 1, 1)
            return {"created": int(created), "createdTasks": [task] if created else [], "prewarmQueued": 0}

        async def sync_library_and_prewarm(self, force=False):
            return {}

    async def scenario():
        center = JobCenter(connection, pipeline_double(connection, FakePipeline()), SimpleNamespace())
        center.start()
        try:
            job_id = center.enqueue_reconcile(subscription["id"])["jobId"]
            for _ in range(100):
                if center.store.get(job_id)["state"] == "succeeded":
                    break
                await asyncio.sleep(0.01)
            assert center.store.get(job_id)["state"] == "succeeded"
            relations = center.store.relations(job_id)
            assert len(relations) == 1
            assert relations[0]["item_type"] == "pipeline_task"
            assert relations[0]["relation_type"] == "related"
            assert pipeline_store.get_task(relations[0]["item_id"])["state"] == "pending_search"
        finally:
            await center.stop()

    asyncio.run(scenario())




def test_subscription_history_reset_keeps_other_subscription_and_current_receipts(tmp_path):
    connection = database(tmp_path)
    repo = SubscriptionRepo(connection)
    store = configured_store(connection)
    for identifier, tmdb in [("first",70001),("other",70002)]:
        repo.add({"id":identifier,"title":identifier,"tmdb_id":tmdb,"kind":"movie","enabled":True})
    first, _ = store.create_task(repo.fetch_all()[1])
    other, _ = store.create_task(repo.fetch_all()[0])
    store.cancel(first["id"])
    before = store.get_task(other["id"])
    result = store.clear_subscription_history(first["subscription_id"])
    assert result["retainedTasks"] == 1 and result["tasks"] == 0
    assert store.get_task(first["id"])["history_hidden_at"]
    assert store.get_task(other["id"]) == before


def test_resource_link_check_and_permanent_recheck_restore_share(tmp_path):
    connection = database(tmp_path)
    resources = ResourceCatalog(connection)
    pipeline_store = configured_store(connection)
    url = "https://115.com/s/recheck-job"
    resource_id, _ = resources.ingest(
        "telegram", "复核作业测试资源", url,
        source_key="telegram:recheck-job", access_code="1357",
    )
    resources.mark_share_invalid(
        resource_share_hash(url), "share_expired", "分享已过期"
    )
    client = SimpleNamespace(validate_share=AsyncMock(return_value={"state": "ok"}))

    class FakePipeline:
        def __init__(self):
            self.resources = resources
            self.store = pipeline_store
            self.subscription_repo = SimpleNamespace(fetch_all=lambda: [])
            self.config = AppConfig()
            self.snapshots = SimpleNamespace(require_current=lambda: None)

        async def check_links(self, candidates):
            checks = [
                {
                    "url": candidate["url"]
                    + (f"?password={candidate['_access_code']}" if candidate.get("_access_code") else ""),
                    "state": "ok",
                    "summary": "可用",
                    "checked_at": iso(),
                    "expires_at": iso(utcnow() + timedelta(hours=1)),
                }
                for candidate in candidates
            ]
            self.store.cache_link_health(checks)
            return self.store.link_health_for([check["url"] for check in checks])

        def default_drive(self):
            return {"id": "drive"}, client

    async def scenario():
        center = JobCenter(connection, pipeline_double(connection, FakePipeline()), SimpleNamespace())
        center.start()
        try:
            ordinary = center.enqueue_resource_check([resource_id])["jobId"]
            for _ in range(100):
                if center.store.get(ordinary)["state"] == "succeeded":
                    break
                await asyncio.sleep(0.01)
            assert center.store.get(ordinary)["state"] == "succeeded"

            recheck = center.enqueue_permanent_recheck([resource_id])["jobId"]
            for _ in range(100):
                if center.store.get(recheck)["state"] == "succeeded":
                    break
                await asyncio.sleep(0.01)
            assert center.store.get(recheck)["state"] == "succeeded"
        finally:
            await center.stop()

    asyncio.run(scenario())
    assert client.validate_share.await_count == 1
    assert resources.resource_detail(resource_id)["permanentState"] is None
    assert connection.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0


def test_all_job_handlers_and_read_model_variants(tmp_path):
    connection = database(tmp_path)
    repo = SubscriptionRepo(connection)
    subscription = {
        "id": "sub-all-handlers",
        "title": "作业处理测试剧",
        "tmdb_id": 49001,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "剧集",
    }
    repo.add(subscription)
    pipeline_store = configured_store(connection)
    resources = ResourceCatalog(connection)

    class FullPipeline:
        def __init__(self):
            self.subscription_repo = repo
            self.store = pipeline_store
            self.resources = resources
            self.refresh_records = []

        def record_resource_refresh(self, subscription_id, **values):
            self.refresh_records.append((subscription_id, values))

        async def sync_library_and_prewarm(self, force=False):
            return {"force": force}

        async def reconcile_subscription(self, item, *, force=False):
            pipeline_store.create_task(item, 1, 1)
            return {"created": 1}

        def prewarm_subscription(self, item, priority, reason, force, fetch_ids):
            assert item["id"] == subscription["id"]
            result = resources.schedule_fetch(
                "pansou", item["title"], "tv", 1,
                priority=priority, reason=reason, force=force,
            )
            fetch_ids.append(result["jobId"])

        async def process_resource_fetch(self):
            with connection:
                connection.execute(
                    """UPDATE resource_fetch_job
                          SET state = 'completed', completed_at = ?, updated_at = ?
                        WHERE state = 'pending'""",
                    (iso(), iso()),
                )

        def classify_collected_resources(self):
            return {"bindings": 0}

        def retry_task(self, task_id):
            return pipeline_store.retry(task_id)

    class FullTelegram:
        def __init__(self):
            self.cleared = []

        def enqueue_sync(self, channel_id, mode):
            channel = connection.execute(
                "SELECT id FROM telegram_channel WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            internal_id = channel["id"]
            job_id = f"tg-{mode}"
            now = iso()
            with connection:
                connection.execute(
                    """INSERT OR REPLACE INTO telegram_sync_job
                       (id, channel_id, mode, state, priority, limit_count,
                        next_run_at, created_at, updated_at, completed_at)
                       VALUES (?, ?, ?, 'completed', 20, 100, ?, ?, ?, ?)""",
                    (job_id, internal_id, mode, now, now, now, now),
                )
                connection.execute(
                    """INSERT INTO telegram_sync_event
                       (id, channel_id, kind, status, message_count,
                        resource_count, created_at)
                       VALUES (?, ?, ?, 'success', 23, 2, ?)""",
                    (f"event-{mode}", internal_id, mode, now),
                )
            return {"id": job_id, "created": True}

        async def process_one_sync(self, progress=None, cancel_check=None):
            return False

        def clear_index(self, channel_id=None):
            self.cleared.append(channel_id)
            return {"messages": 2, "origins": 1}

        def prepare_recent_index(self, parent_job_id, since_at, channel_id=None):
            self.recent_parent = parent_job_id
            self.recent_since_at = since_at
            self.recent_channel_id = channel_id
            return {}

        async def process_recent_index_chunk(self, parent_job_id, cancel_check=None):
            assert parent_job_id == self.recent_parent
            assert callable(cancel_check)
            return {
                "state": "completed", "processedCount": 200,
                "resourceCount": 12, "uniqueResourceCount": 10,
                "chunkResourceCount": 12,
                "channels": [{"id": "channel-row", "title": "测试频道"}],
            }

    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-row', '123456', '测试频道', 'public', 50, 1,
                       'available', ?, ?)""",
            (now, now),
        )

    pipeline = FullPipeline()
    telegram = FullTelegram()
    center = JobCenter(connection, pipeline_double(connection, pipeline), telegram)

    async def execute_public_job(job_id):
        acquired = center.store.acquire()
        assert acquired["id"] == job_id
        await center._execute(acquired)
        current = center.store.get(job_id)
        if current["state"] == "running":
            center.store.finish(job_id, "succeeded", "测试完成")

    prewarm = center.enqueue_prewarm(subscription["id"])["jobId"]
    asyncio.run(execute_public_job(prewarm))
    assert center.store.get(prewarm)["state"] == "succeeded"
    assert center.store.relations(prewarm)[0]["item_type"] == "resource_fetch"

    search_task, _ = pipeline_store.create_task(subscription, 1, 2)
    pansou = center.enqueue_resource_search(
        search_task["id"], "另一个标题", "tv", 1, source="manual"
    )["jobId"]
    asyncio.run(execute_public_job(pansou))
    assert center.store.get(pansou)["state"] == "succeeded"

    sync = center.enqueue_telegram_sync("123456", "backfill")["jobId"]
    asyncio.run(execute_public_job(sync))
    assert center.store.get(sync)["progress_current"] == 23

    recent = center.enqueue_telegram_recent_index()["jobId"]
    asyncio.run(execute_public_job(recent))
    assert center.store.get(recent)["state"] == "succeeded"
    assert center.store.get(recent)["progress_current"] == 200
    assert telegram.recent_channel_id is None

    clear = center.enqueue_index_clear("123456")["jobId"]
    asyncio.run(execute_public_job(clear))
    assert telegram.cleared == ["123456"]

    task = pipeline_store.list_tasks(subscription_id=subscription["id"])[0]
    pipeline_store.transition(
        task["id"], TaskState.SEARCHING, "search", "开始测试检索"
    )
    pipeline_store.fail(
        task["id"], "search", "test", "测试失败", True,
        TaskState.PENDING_SEARCH,
    )
    retry = center.enqueue_batch_retry([task["id"]])["jobId"]
    asyncio.run(execute_public_job(retry))
    assert center.store.relations(retry)[0]["item_type"] == "pipeline_task"

    assert center.enqueue_automation("subscription.reconcile", "scheduled")["jobId"]
    assert center.enqueue_automation(
        "subscription.reconcile", "scheduled"
    )["jobId"]
    with pytest.raises(KeyError):
        center.enqueue_automation("unknown", "manual")
    unknown = center.store.enqueue(
        module="system", kind="unknown", title="未知作业", source="manual",
        target_type="system", target_id="unknown",
    )["job"]
    with pytest.raises(RuntimeError, match="不支持"):
        asyncio.run(center._execute(unknown))

    read = JobReadModel(connection, center.store, tasks=pipeline.store, manual_pack_gaps=lambda identifier: pipeline.manual_pack_gaps(identifier))
    summary = read.summary()
    assert set(summary["modules"]) == {"media", "resources", "sync", "system"}
    page = read.list(limit=2)
    assert len(page["items"]) == 2
    assert page["nextCursor"]
    second_page = read.list(cursor=page["nextCursor"], limit=20)
    assert second_page["items"]
    assert read._decode_cursor("invalid") == (None, None, None)
    assert read._timestamp(None) == 0
    assert read._timestamp("invalid") == 0

    resource_child = connection.execute(
        "SELECT * FROM resource_fetch_job LIMIT 1"
    ).fetchone()
    resource_detail = read.detail(f"resource:{resource_child['id']}")
    assert resource_detail["module"] == "resources"
    telegram_detail = read.detail("telegram:tg-backfill")
    assert telegram_detail["module"] == "sync"
    with pytest.raises(KeyError):
        read.detail("resource:missing")
    with pytest.raises(KeyError):
        read.detail("telegram:missing")
    with pytest.raises(ValueError):
        JobCommands(read.conn, read.tasks, read.store, read).retry("resource:child")
    with pytest.raises(ValueError):
        JobCommands(read.conn, read.tasks, read.store, read).cancel("telegram:child")
    connection.close()


def test_telegram_parent_yields_until_child_retry_window(tmp_path):
    connection = database(tmp_path)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-retry', '123456', '测试频道', 'public', 50, 1,
                       'retrying', ?, ?)""",
            (now, now),
        )
        connection.execute(
            """INSERT INTO telegram_sync_job
               (id, channel_id, mode, state, priority, limit_count,
                next_run_at, created_at, updated_at)
               VALUES ('child-retry', 'channel-retry', 'incremental', 'pending',
                       50, 500, ?, ?, ?)""",
            (iso(utcnow() + timedelta(minutes=5)), now, now),
        )

    class Telegram:
        def enqueue_sync(self, channel_id, mode):
            assert channel_id == "123456"
            assert mode == "incremental"
            return {"id": "child-retry", "created": False}

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    job_id = center.enqueue_telegram_sync("123456", "incremental")["jobId"]
    acquired = center.store.acquire()
    with pytest.raises(_JobDeferred):
        asyncio.run(center._execute(acquired))
    parent = center.store.get(job_id)
    assert parent["state"] == "queued"
    assert parent["next_run_at"]
    assert connection.execute(
        "SELECT state FROM telegram_sync_job WHERE id = 'child-retry'"
    ).fetchone()[0] == "pending"
    connection.close()


def test_telegram_sync_fails_once_the_retry_budget_is_used_up(tmp_path):
    """代理断了就一直退避重试，队列里只会多出几个永远「等待中」的作业。"""

    connection = database(tmp_path)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-dead', '654321', '断线频道', 'public', 50, 1,
                       'retrying', ?, ?)""",
            (now, now),
        )
        connection.execute(
            """INSERT INTO telegram_sync_job
               (id, channel_id, mode, state, priority, limit_count,
                attempt_count, failure_code, next_run_at, created_at, updated_at)
               VALUES ('child-dead', 'channel-dead', 'incremental', 'pending',
                       50, 500, ?, 'telegram_connection_error', ?, ?, ?)""",
            (
                TELEGRAM_SYNC_MAX_ATTEMPTS,
                iso(utcnow() + timedelta(hours=6)),
                # 次数够了还不算，这一轮同步得真的卡了足够久。
                iso(utcnow() - timedelta(hours=3)), now,
            ),
        )

    abandoned = []

    class Telegram:
        def enqueue_sync(self, channel_id, mode):
            return {"id": "child-dead", "created": False}

        def abandon_sync_job(self, job_id, failure_code):
            abandoned.append((job_id, failure_code))
            with connection:
                connection.execute(
                    """UPDATE telegram_sync_job SET state = 'failed',
                       failure_code = ?, updated_at = ? WHERE id = ?""",
                    (failure_code, iso(), job_id),
                )

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    job_id = center.enqueue_telegram_sync("654321", "incremental")["jobId"]
    acquired = center.store.acquire()
    with pytest.raises(_JobExecutionError) as raised:
        asyncio.run(center._execute(acquired))
    assert raised.value.code == "telegram_unreachable"
    assert "代理" in str(raised.value)
    assert abandoned == [("child-dead", "telegram_connection_error")]
    # 子作业退出 pending 之后，修好网络再同步一次就是全新的重试预算。
    assert connection.execute(
        "SELECT state FROM telegram_sync_job WHERE id = 'child-dead'"
    ).fetchone()[0] == "failed"
    assert center.store.get(job_id)["state"] == "running"
    connection.close()


def test_a_sync_that_crashed_in_our_own_code_does_not_blame_the_proxy(tmp_path):
    """认不出来的异常照样会攒满重试预算，但它不是「连不上」。

    ``_classify_sync_error`` 的兜底是 ``telegram_<类名>``，按暂时失败重试——对未知
    错误这是对的。可触顶那条消息从前一律写「请检查代理到 Telegram 的出口」，于是
    生产上两条 ``telegram_valueerror``（解析分享链接时抛的）把人指去查一条根本没坏
    的代理。错误码里已经带着异常类型名了，把它交给日志比甩给网络有用。
    """

    connection = database(tmp_path)
    abandoned = []

    class Telegram:
        def abandon_sync_job(self, job_id, failure_code):
            abandoned.append((job_id, failure_code))

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    # 次数和时长都得满足，否则守卫直接返回。
    row = {
        "attempt_count": TELEGRAM_SYNC_MAX_ATTEMPTS,
        "created_at": iso(utcnow() - timedelta(hours=3)),
        "failure_code": "telegram_valueerror",
    }

    with pytest.raises(_JobExecutionError) as raised:
        center.telegram_jobs.guard_telegram_attempts("child-crash", row)
    assert raised.value.code == "telegram_sync_failed"
    assert "代理" not in str(raised.value)
    assert "telegram_valueerror" in str(raised.value)
    # 不论哪种原因，子作业都要退出 pending，否则它会永远挂在队列里。
    assert abandoned == [("child-crash", "telegram_valueerror")]

    row["failure_code"] = "telegram_connection_error"
    with pytest.raises(_JobExecutionError) as raised:
        center.telegram_jobs.guard_telegram_attempts("child-offline", row)
    assert raised.value.code == "telegram_unreachable"
    assert "代理" in str(raised.value)
    connection.close()


def test_telegram_sync_keeps_retrying_while_the_outage_is_still_young(tmp_path):
    """超时重排是三十秒一轮，光数次数会把一次代理重启也判成永久故障。"""

    connection = database(tmp_path)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-young', '765432', '刚断线', 'public', 50, 1,
                       'retrying', ?, ?)""",
            (now, now),
        )
        connection.execute(
            """INSERT INTO telegram_sync_job
               (id, channel_id, mode, state, priority, limit_count,
                attempt_count, failure_code, next_run_at, created_at, updated_at)
               VALUES ('child-young', 'channel-young', 'incremental', 'pending',
                       50, 500, ?, 'telegram_connection_error', ?, ?, ?)""",
            (
                TELEGRAM_SYNC_MAX_ATTEMPTS + 20,
                iso(utcnow() + timedelta(minutes=5)),
                iso(utcnow() - timedelta(minutes=12)), now,
            ),
        )

    abandoned = []

    class Telegram:
        def enqueue_sync(self, channel_id, mode):
            return {"id": "child-young", "created": False}

        def abandon_sync_job(self, job_id, failure_code):
            abandoned.append(job_id)

    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), Telegram())
    center.enqueue_telegram_sync("765432", "incremental")
    acquired = center.store.acquire()
    with pytest.raises(_JobDeferred):
        asyncio.run(center._execute(acquired))
    assert abandoned == []
    assert connection.execute(
        "SELECT state FROM telegram_sync_job WHERE id = 'child-young'"
    ).fetchone()[0] == "pending"
    connection.close()


def test_queue_wait_is_measured_from_the_next_run_time(tmp_path):
    """退避中的作业没有在等，它是被约到了将来。"""

    connection = database(tmp_path)
    store = JobStore(connection)
    read_model = JobReadModel(connection, store)
    job = enqueue(store, "wait-window")["job"]
    with connection:
        connection.execute(
            "UPDATE job_run SET created_at = ?, next_run_at = ? WHERE id = ?",
            (
                iso(utcnow() - timedelta(hours=13)),
                iso(utcnow() + timedelta(hours=6)),
                job["id"],
            ),
        )
    assert read_model.queue_summary()["sync"]["oldestWaitSeconds"] == 0

    with connection:
        connection.execute(
            "UPDATE job_run SET next_run_at = ? WHERE id = ?",
            (iso(utcnow() - timedelta(minutes=30)), job["id"]),
        )
    assert read_model.queue_summary()["sync"]["oldestWaitSeconds"] >= 1790
    connection.close()


def test_queue_backlog_is_grouped_by_function_not_lane(tmp_path):
    """积压是报给人看的，用的必须是界面上那套功能名，不是调度用的 lane。"""

    connection = database(tmp_path)
    store = JobStore(connection)
    read_model = JobReadModel(connection, store)
    store.enqueue(
        module="resources", kind="pansou_search", title="检索",
        source="manual", target_type="task", target_id="t-1",
    )
    store.enqueue(
        module="system", kind="strm_rebuild", title="重建 STRM",
        source="manual", target_type="library", target_id="all",
    )

    summary = read_model.queue_summary()
    assert set(summary) == set(FUNCTIONS)
    # resources 这条 lane 在界面上叫「检索」，和筛选条里那一格同名。
    assert summary["search"]["queued"] == 1
    assert summary["system"]["queued"] == 1
    assert summary["sync"]["queued"] == 0
    connection.close()


def test_state_buckets_count_and_filter_terminal_tasks(tmp_path):
    """界面按状态分段，所以「已完成」必须算得出来，也筛得出来。"""

    connection = database(tmp_path)
    subscription = {
        "id": "bucket-sub", "title": "分段测试剧", "tmdb_id": 91003,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    pipeline_store = configured_store(connection)
    adopted, _ = pipeline_store.create_task(subscription, 1, 1)
    pipeline_store.set_fields(adopted["id"], state="adopted")
    waiting, _ = pipeline_store.create_task(subscription, 1, 2)
    pipeline_store.set_fields(waiting["id"], state="awaiting_selection")

    store = JobStore(connection)
    failed = enqueue(store, "bucket-failed")["job"]
    store.finish(failed["id"], "failed", "失败", failure_code="test")
    read_model = JobReadModel(connection, store, tasks=pipeline_store)

    functions = read_model.summary()["functions"]
    # 「已由其他来源入库」也是走到头了，不能算成排队中。
    assert functions["delivery"]["succeeded"] == 1
    assert functions["delivery"]["queued"] == 0
    assert functions["search"]["waitingUser"] == 1

    attention = read_model.list(states=["waiting_user", "failed"])["items"]
    assert {item["id"] for item in attention} == {
        f"media:{waiting['id']}", f"job:{failed['id']}",
    }
    done = read_model.list(states=["succeeded", "cancelled"])["items"]
    assert [item["id"] for item in done] == [f"media:{adopted['id']}"]
    assert [item["state"] for item in done] == ["succeeded"]
    connection.close()


def _rebuild_center(tmp_path, connection, base_url):
    media_root = tmp_path / "media"
    (media_root / "电影").mkdir(parents=True, exist_ok=True)
    pipeline = SimpleNamespace(config=SimpleNamespace(
        redirectBaseURL=base_url, localMediaRoot=str(media_root),
    ))
    return media_root, JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())


def test_strm_rebuild_repoints_our_files_and_leaves_foreign_ones_alone(tmp_path):
    connection = database(tmp_path)
    media_root, center = _rebuild_center(
        tmp_path, connection, "https://media.example.com"
    )
    ours = media_root / "电影" / "测试电影.strm"
    ours.write_text(
        "http://127.0.0.1:11580/redirect?path=%2FMedia%2Fa.mkv"
        "&pickcode=pick1&driveId=drive-a",
        encoding="utf-8",
    )
    # 另一个工具写进同一棵媒体树的文件，形状不同，必须原样保留。
    foreign = media_root / "电影" / "旧片.strm"
    foreign_url = "http://127.0.0.1:1152/play115/pick/1/SHA1/9/name.mkv"
    foreign.write_text(foreign_url, encoding="utf-8")

    job_id = center.enqueue_strm_rebuild()["jobId"]
    asyncio.run(center._strm_rebuild(center.store.get(job_id)))

    rebuilt = ours.read_text(encoding="utf-8")
    assert rebuilt.startswith("https://media.example.com/redirect?")
    assert parse_redirect_url(rebuilt) == ("/Media/a.mkv", "pick1", "drive-a")
    assert verify_signature(
        "/Media/a.mkv", "pick1", "drive-a",
        parse_qs(urlsplit(rebuilt).query)["sig"][0],
    )
    assert foreign.read_text(encoding="utf-8") == foreign_url

    # 再跑一次不该重写任何文件，内容一致时直接跳过。
    before = ours.stat().st_mtime_ns
    asyncio.run(center._strm_rebuild(center.store.get(job_id)))
    assert ours.stat().st_mtime_ns == before


def _generate_center(tmp_path, connection, tree):
    """带 115 目录的作业中心：全量生成的取材方是云端，不是本地也不是库。"""
    media_root = tmp_path / "media"
    (media_root / "剧集" / "某剧" / "Season 1").mkdir(parents=True, exist_ok=True)

    class Drive:
        async def list(self, path, *, strict=False, fresh=False):
            return tree.get(path, [])

    pipeline = SimpleNamespace(
        config=SimpleNamespace(
            redirectBaseURL="https://media.example.com",
            localMediaRoot=str(media_root),
            targetDir="/Media",
        ),
        default_drive=lambda: ({"id": "drive-a"}, Drive()),
    )
    CloudDriveRepo(connection).add({"id": "drive-a", "name": "115 fixture", "kind": "pan115"})
    return media_root, JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())


def _cloud(path, *, directory=False, pickcode="pc", size=0):
    return CloudFile(
        id=path, name=path.rsplit("/", 1)[-1], path=path, size=size,
        is_directory=directory, pickcode="" if directory else pickcode,
        parent_id=path.rsplit("/", 1)[0] or "/",
    )


class _TempDrive:
    """A 115 stand-in with just enough file system to be organized into."""

    def __init__(self, tree, failing=()):
        self.tree = {path: list(items) for path, items in tree.items()}
        self.failing = set(failing)
        self.deleted = []
        self.renamed = []
        self.moved = []

    def _locate(self, fid):
        for parent, items in self.tree.items():
            for item in items:
                if item.id == fid:
                    return parent, item
        return None, None

    async def get_dir_id(self, path):
        return path

    async def ensure_dir_id(self, path):
        self.tree.setdefault(path, [])
        return path

    async def list(self, path, *, strict=False, fresh=False):
        if path in self.failing:
            raise RuntimeError("115 目录读取失败")
        return list(self.tree.get(path, []))

    async def directory_sample(self, path):
        entries = self.tree.get(path, [])
        sample = entries[:1000]
        folders = sum(item.is_directory for item in sample)
        return {"sampleFolders": folders, "sampleFiles": len(sample) - folders,
                "total": len(entries), "partial": len(entries) > len(sample)}

    async def delete_file_id(self, fid, parent_cid=None):
        self.deleted.append(fid)
        self.tree.pop(fid, None)
        for key, items in self.tree.items():
            self.tree[key] = [item for item in items if item.id != fid]

    async def rename_file(self, fid, new_name):
        parent, item = self._locate(fid)
        assert item is not None, fid
        self.renamed.append((fid, new_name))
        item.name = new_name
        item.path = f"{parent}/{new_name}"

    async def move_file_id(self, fid, to_cid):
        parent, item = self._locate(fid)
        assert item is not None, fid
        self.moved.append((fid, to_cid))
        self.tree[parent] = [row for row in self.tree[parent] if row.id != fid]
        item.path = f"{to_cid}/{item.name}"
        item.parent_id = to_cid
        self.tree.setdefault(to_cid, []).append(item)

    def invalidate_directory_cache(self, cid):
        pass

    def invalidate_directory_path_cache(self, *paths):
        pass


class _TempPipeline:
    """The slice of PipelineEngine that 整理临时目录 borrows, on a real database."""

    titles = staticmethod(PipelineEngine.titles)
    category = staticmethod(PipelineEngine.category)

    def __init__(self, connection, drive, temp_dir, media_root, rule):
        self.config = SimpleNamespace(
            tempDir=temp_dir, targetDir="/Media",
            localMediaRoot=str(media_root or ""), organizeDedupeRule=rule,
        )
        CloudDriveRepo(connection).add({"id": "drive-a", "name": "115 fixture", "kind": "pan115", "is_default": True})
        self._drive_metadata = next(drive for drive in CloudDriveRepo(connection).fetch_all() if drive["id"] == "drive-a")
        self.store = configured_store(connection)
        self.subscription_repo = SubscriptionRepo(connection)
        self.organizer = AutoOrganizer()
        if media_root:
            from pathlib import Path
            from app.application.asset_inventory import register_root
            Path(media_root).mkdir(parents=True, exist_ok=True)
            root = register_root(connection, Path(media_root), initialize_marker=True, mount_confirmed=True)
            self.config.inventory = {"source":"filesystem", "rootId":root["id"], "bindingVersion":1}
        self._drive = drive

    def default_drive(self):
        return self._drive_metadata, self._drive


def _cleanup_center(
    connection, drive, temp_dir="/MediaTemp", media_root=None, rule="quality",
):
    return JobCenter(
        connection,
        pipeline_double(connection, _TempPipeline(connection, drive, temp_dir, media_root, rule)),
        SimpleNamespace(),
    )


@pytest.mark.parametrize("operation", ["temp_organize", "strm_generate", "temp_import_apply"])
def test_selected_drive_is_protected_before_first_cloud_request(tmp_path, operation):
    from app.repositories import DriveInUseError

    conn = database(tmp_path)
    other = sqlite3.connect(tmp_path / "jobs.sqlite")
    other.row_factory = sqlite3.Row
    drive = _TempDrive({})
    center = _cleanup_center(conn, drive, media_root=tmp_path / "media")
    center.pipeline.config.redirectBaseURL = "https://media.example.com"
    repo = CloudDriveRepo(other)

    async def stop_at_first_request(*args, **kwargs):
        with pytest.raises(DriveInUseError, match=job_id):
            repo.delete("drive-a")
        raise RuntimeError("first cloud request reached")

    try:
        if operation == "temp_organize":
            job_id = center.enqueue_temp_organize()["jobId"]
            drive.get_dir_id = stop_at_first_request
            execute = center._temp_organize
        elif operation == "strm_generate":
            job_id = center.enqueue_strm_generate(mode="apply")["jobId"]
            drive.list = stop_at_first_request
            execute = center._strm_generate
        else:
            job_id = center.store.enqueue(
                module="system",
                kind="temp_import_apply",
                title="人工视频入库",
                source="manual",
                target_type="cloud_temp_import",
                target_id="preview-1",
                metadata={
                    "groups": [{"groupId": "g1", "title": "演示", "tmdbId": 1, "kind": "movie", "category": "电影"}],
                    "files": [{
                        "groupId": "g1", "status": "ready", "season": 0, "episode": 0,
                        "source": {"id": "f1", "path": "/MediaTemp/演示.mkv", "name": "演示.mkv", "size": 100},
                        "plan": {"targetFolder": "/Media/电影/演示", "cloudPath": "/Media/电影/演示/演示.mkv"},
                    }],
                    "postprocess": {},
                },
            )["job"]["id"]
            drive.list = stop_at_first_request
            execute = center._temp_import_apply
        job = center.store.acquire_for_lane("system")
        assert job["id"] == job_id
        if operation == "temp_import_apply":
            with pytest.raises(RuntimeError, match="未完成"):
                asyncio.run(execute(job))
            assert json.loads(center.store.get(job_id)["metadata_json"])["executionDriveId"] == "drive-a"
            with pytest.raises(DriveInUseError, match=job_id):
                repo.delete("drive-a")
        else:
            with pytest.raises(RuntimeError, match="first cloud request reached"):
                asyncio.run(execute(job))
        center.store.finish(job_id, "failed", "fixture")
        repo.delete("drive-a")
        with pytest.raises(ValueError, match="云盘已移除"):
            center.store.retry(job_id)
    finally:
        other.close()
        conn.close()


def test_deleted_drive_cannot_be_bound_by_a_stale_worker_selection(tmp_path):
    conn = database(tmp_path)
    drive = _TempDrive({})
    center = _cleanup_center(conn, drive, media_root=tmp_path / "media")
    job_id = center.enqueue_temp_organize()["jobId"]
    job = center.store.acquire_for_lane("system")
    # The test pipeline still returns its cached client after account removal.
    CloudDriveRepo(conn).delete("drive-a")
    drive.get_dir_id = AsyncMock()
    try:
        with pytest.raises(ValueError, match="云盘已移除"):
            asyncio.run(center._temp_organize(job))
        drive.get_dir_id.assert_not_awaited()
        assert "executionDriveId" not in json.loads(center.store.get(job_id)["metadata_json"])
    finally:
        conn.close()


def _run_temp_organize(center, preview=False):
    job_id = center.enqueue_temp_organize(preview=preview)["jobId"]
    asyncio.run(center._temp_organize(center.store.get(job_id)))
    return job_id


def test_scheduled_temp_ignores_entire_manual_import_tree(tmp_path):
    connection = database(tmp_path)
    manual = "/MediaTemp/人工入库"
    child = manual + "/一念永恒 第3季"
    video = child + "/[GM-Team][国漫][一念永恒 第3季][59][1080P].mp4"
    drive = _TempDrive({
        "/MediaTemp": [_cloud(manual, directory=True)],
        manual: [_cloud(child, directory=True)],
        child: [_cloud(video, size=100)],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    (tmp_path / "media").mkdir(exist_ok=True)
    asyncio.run(center._temp_organize(center.store.get(center.enqueue_temp_organize()["jobId"])))
    assert drive.deleted == []
    assert drive.moved == []
    assert drive.tree[child][0].path == video


def test_manual_preview_batches_large_collections_without_splitting_works(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    collection = root + "/动画电影"
    tree = {root: [_cloud(collection, directory=True)], collection: []}
    for index in range(51):
        folder = f"{collection}/作品{index:03d}"
        tree[collection].append(_cloud(folder, directory=True))
        tree[folder] = [_cloud(f"{folder}/正片.mkv", size=100)]
    extra = f"{collection}/作品000/花絮"
    tree[f"{collection}/作品000"].append(_cloud(extra, directory=True))
    tree[extra] = [_cloud(f"{extra}/附加视频.mp4", size=10)]
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = None

    sources = asyncio.run(center.temp_import_sources())
    assert sources["sampleFolders"] == 1 and sources["sampleFiles"] == 0
    assert sources["total"] == 1 and not sources["partial"] and sources["scopeToken"]
    first_id = center.enqueue_temp_import_preview("动画电影")["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(first_id)))
    first = center.temp_import_view(first_id, limit=100)
    assert first["total"] == 51
    assert len(first["groups"]) == 50
    assert first["groups"][0]["fileCount"] == 2
    assert first["hasMore"] is True
    assert first["nextCursor"] == "作品049"
    assert all(row["source"]["path"].startswith(collection + "/作品")
               for row in first["items"])

    center.store.finish(first_id, "succeeded", "预演完成")
    second_id = center.enqueue_temp_import_preview("动画电影", first["nextCursor"])["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(second_id)))
    second = center.temp_import_view(second_id)
    assert second["total"] == 1
    assert second["hasMore"] is False
    assert second["items"][0]["source"]["path"] == f"{collection}/作品050/正片.mkv"
    assert not drive.deleted and not drive.moved
    connection.close()


def _complete_import_scan(center, run_id):
    for _ in range(100):
        try:
            asyncio.run(center.temp_import_run.execute(center.store.get(run_id)))
        except _JobDeferred:
            continue
        return
    raise AssertionError("人工入库扫描未结束")


def test_new_manual_import_scans_more_than_50_folders_and_500_videos(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    collection = root + "/动画电影"
    tree = {root: [_cloud(collection, directory=True)], collection: []}
    for index in range(51):
        folder = f"{collection}/作品{index:03d}"
        tree[collection].append(_cloud(folder, directory=True))
        tree[folder] = [_cloud(f"{folder}/正片{number:02d}.mkv", size=100)
                        for number in range(10)]
    center = _cleanup_center(connection, _TempDrive(tree), media_root=tmp_path / "media")
    center.pipeline.tmdb = None
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    view = center.temp_import_run.view(run_id)
    assert view["videos"] == 510
    assert view["directories"] == {"done": 53, "total": 53}
    assert view["counts"]["needs_identification"] == 51
    page = center.temp_import_run.groups(run_id, "attention", 0, 30)
    assert page["total"] == 51 and len(page["items"]) == 30
    assert page["items"][0]["fileCount"] == 10
    assert "pickcode" not in json.dumps(center.temp_import_run.group(run_id, page["items"][0]["groupId"]))
    assert not center.pipeline._drive.deleted and not center.pipeline._drive.moved


def test_new_manual_import_keeps_bdmv_as_one_unsupported_group(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    movie = root + "/电影/某电影 (2020)"
    bdmv = movie + "/BDMV/STREAM"
    tree = {
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(movie, directory=True)],
        movie: [_cloud(movie + "/BDMV", directory=True)],
        movie + "/BDMV": [_cloud(bdmv, directory=True)],
        bdmv: [_cloud(f"{bdmv}/{number:05d}.m2ts", size=100) for number in range(4)],
    }
    center = _cleanup_center(connection, _TempDrive(tree), media_root=tmp_path / "media")
    center.pipeline.tmdb = None
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    items = center.temp_import_run.groups(run_id, "unsupported", 0, 30)
    assert items["total"] == 1
    assert items["items"][0]["fileCount"] == 4
    assert items["items"][0]["reason"] == "BDMV 原盘暂不支持"


def test_new_manual_import_compares_all_temp_copies_before_auto_queue(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folders = [root + f"/电影{index}/流浪地球 (2019)" for index in (1, 2)]
    folders.append(root + "/电影3/独行月球 (2022)")
    tree = {root: [_cloud(root + f"/电影{index}", directory=True) for index in (1, 2, 3)]}
    for index, folder in enumerate(folders, 1):
        parent = folder.rsplit("/", 1)[0]
        tree[parent] = [_cloud(folder, directory=True)]
        tree[folder] = [_cloud(folder + f"/版本{index}.mkv", size=index * 100)]
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")

    async def search_movie(title):
        if title == "流浪地球":
            return [TMDBCandidate(535167, title, None, 2019, None, [], "zh", release_date="2019-02-05")]
        return [TMDBCandidate(795514, title, None, 2022, None, [], "zh", release_date="2022-07-29")]

    center.pipeline.tmdb = SimpleNamespace(search_movie=search_movie)
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    view = center.temp_import_run.view(run_id)
    assert view["counts"]["needs_identification"] == 2
    assert view["counts"]["queued"] == 1
    apply = connection.execute(
        "SELECT metadata_json FROM job_run WHERE kind='temp_import_apply'"
    ).fetchone()
    assert apply is not None
    assert "files" not in json.loads(apply["metadata_json"])
    assert not drive.deleted and not drive.moved


def test_new_manual_import_resumes_directory_scan_after_read_failure(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folders = [f"{root}/作品{index:02d}" for index in range(30)]
    tree = {root: [_cloud(folder, directory=True) for folder in folders]}
    tree.update({folder: [_cloud(folder + "/正片.mkv", size=100)] for folder in folders})
    drive = _TempDrive(tree, failing={folders[-1]})
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = None
    run_id = center.temp_import_run.start()["jobId"]
    with pytest.raises(RuntimeError, match="目录读取失败"):
        _complete_import_scan(center, run_id)
    before = center.temp_import_run.view(run_id)
    assert before["directories"]["done"] > 0
    center.store.finish(run_id, "failed", "读取失败")
    assert center.temp_import_run.start()["jobId"] == run_id
    drive.failing.clear()
    _complete_import_scan(center, run_id)
    after = center.temp_import_run.view(run_id)
    assert after["videos"] == 30
    assert after["directories"] == {"done": 31, "total": 31}


def test_manual_import_never_offers_recycling_as_a_conflict_resolution(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球.2019.2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = SimpleNamespace(
        search_movie=AsyncMock(return_value=[TMDBCandidate(
            535167, "流浪地球", None, 2019, None, [], "zh", release_date="2019-02-05",
        )]),
        media_details=AsyncMock(return_value={"id": 535167, "title": "流浪地球",
                                             "releaseDate": "2019-02-05"}),
    )
    initial = asyncio.run(center.pipeline.organizer.organize_task_file(
        drive, drive.tree[folder][0],
        {"title": "流浪地球", "tmdb_id": 535167, "media_kind": "movie", "season": None, "episode": None},
        "电影", "/Media", metadata={"title": "流浪地球", "tmdb_id": 535167,
                                      "release_date": "2019-02-05"}, rule="quality", dry_run=True,
    ))
    rival = initial["targetFolder"] + "/流浪地球.2019.1080p.mkv"
    drive.tree[initial["targetFolder"]] = [_cloud(rival, size=500)]
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    listed = center.temp_import_run.groups(run_id, "recycle", 0, 30)
    assert listed["total"] == 0
    assert not drive.deleted and not drive.moved
    assert drive.tree[initial["targetFolder"]][0].path == rival
    assert drive.tree[folder][0].path == video
    connection.close()


def test_new_manual_import_moves_large_group_in_resumable_chunks(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/剧集/测试剧 (2020)"
    drive = _TempDrive({
        root: [_cloud(root + "/剧集", directory=True)],
        root + "/剧集": [_cloud(folder, directory=True)],
        folder: [_cloud(f"{folder}/测试剧.S01E{index:02d}.1080p.mkv", size=1000)
                 for index in range(1, 26)],
    })
    local_root = tmp_path / "media"
    local_root.mkdir(exist_ok=True)
    center = _cleanup_center(connection, drive, media_root=local_root)
    center.pipeline.config.redirectBaseURL = "http://192.168.0.4:11580"
    center.pipeline.tmdb = SimpleNamespace(
        search_tv=AsyncMock(return_value=[TMDBCandidate(
            1234, "测试剧", None, 2020, None, [], "zh", release_date="2020-01-01",
        )]),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    center._metadata_scrape = AsyncMock()
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    assert center.temp_import_run.view(run_id)["counts"]["queued"] == 1
    job = connection.execute(
        "SELECT id FROM job_run WHERE kind='temp_import_apply' AND target_id LIKE ?",
        (run_id + "%",),
    ).fetchone()
    assert job is not None
    with pytest.raises(_JobDeferred):
        asyncio.run(center._temp_import_apply(center.store.get(job["id"])))
    assert len(drive.moved) == 20
    assert json.loads(center.store.get(job["id"])["metadata_json"])["moveCursor"] == 20
    asyncio.run(center._temp_import_apply(center.store.get(job["id"])))
    assert len(drive.moved) == 25
    assert center.temp_import_run.view(run_id)["counts"]["imported"] == 1


def test_auto_import_write_guard_never_recycles_new_rival(tmp_path):
    source_path = "/MediaTemp/人工入库/电影/流浪地球 (2019)/流浪地球.2019.2160p.mkv"
    parent = source_path.rsplit("/", 1)[0]
    drive = _TempDrive({parent: [_cloud(source_path, size=1000)]})
    organizer = AutoOrganizer()
    task = {"title": "流浪地球", "tmdb_id": 535167, "media_kind": "movie",
            "season": None, "episode": None}
    metadata = {"title": "流浪地球", "tmdb_id": 535167, "release_date": "2019-02-05"}
    planned = asyncio.run(organizer.organize_task_file(
        drive, drive.tree[parent][0], task, "电影", "/Media",
        metadata=metadata, rule="quality", dry_run=True,
    ))
    rival = planned["targetFolder"] + "/流浪地球.2019.1080p.mkv"
    drive.tree[planned["targetFolder"]] = [_cloud(rival, size=500)]
    with pytest.raises(FileExistsError, match="已有该版本"):
        asyncio.run(organizer.organize_task_file(
            drive, drive.tree[parent][0], task, "电影", "/Media",
            metadata=metadata, rule="quality", expected_plan=planned,
        ))
    assert not drive.deleted and not drive.moved and not drive.renamed


def test_manual_preview_reuses_alias_and_blocks_changed_library(tmp_path):
    from app.services.temp_import import episode_hint

    assert episode_hint("[GM-Team][国漫][一念永恒 第3季][59][1080P].mp4", "一念永恒 第3季") == (3, 59)
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/一念永恒 第3季"
    video = folder + "/[GM-Team][国漫][一念永恒 第3季][59][1080P].mp4"
    drive = _TempDrive({root: [_cloud(folder, directory=True)], folder: [_cloud(video, size=100)]})
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = SimpleNamespace(
        search_tv=AsyncMock(return_value=[TMDBCandidate(107371, "一念永恒", None, 2020, None, [], "zh")]),
        search_movie=AsyncMock(return_value=[]),
        media_details=AsyncMock(return_value={"id": 107371, "title": "一念永恒", "releaseDate": "2020-08-12"}),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {
        3: [{"publisher_episode_from": 1, "episode_span": 59,
             "tmdb_season": 1, "episode_offset": 106}],
    })
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    center.store.finish(preview_id, "succeeded", "预演完成")
    first = center.temp_import_view(preview_id)
    assert first["items"][0]["status"] == "choose_work"
    assert "pickcode" not in json.dumps(first)
    choice = {"groups": [{"groupId": first["groups"][0]["groupId"],
                          "tmdbId": 107371, "kind": "tv", "category": "动漫"}],
              "overrides": []}
    reviewed = asyncio.run(center.prepare_temp_import(
        preview_id=preview_id, revision=first["revision"], choices=choice,
    ))
    item = reviewed["items"][0]
    assert item["status"] == "ready"
    assert "/Season 1/" in item["plan"]["cloudPath"]
    assert "S01E165" in item["plan"]["cloudPath"]
    rival = item["plan"]["cloudPath"].replace("1080p", "2160p")
    drive.tree.setdefault(item["plan"]["cloudPath"].rsplit("/", 1)[0], []).append(
        _cloud(rival, size=200),
    )
    apply_id = center.enqueue_temp_import_apply(preview_id, reviewed["revision"], choice)["jobId"]
    with pytest.raises(RuntimeError, match="未完成"):
        asyncio.run(center._temp_import_apply(center.store.get(apply_id)))
    result = center.temp_import_view(preview_id)["items"][0]["result"]
    assert result["status"] == "stale"
    assert not drive.deleted and not drive.moved
    with pytest.raises(RuntimeError, match="未完成"):
        asyncio.run(center._temp_import_apply(center.store.get(apply_id)))


def test_manual_movie_preview_suggests_new_work_without_subscribing(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球.2019.2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = SimpleNamespace(
        search_tv=AsyncMock(return_value=[]),
        search_movie=AsyncMock(return_value=[TMDBCandidate(535167, "流浪地球", None, 2019, None, [], "zh")]),
        media_details=AsyncMock(return_value={"id": 535167, "title": "流浪地球", "releaseDate": "2019-02-05"}),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    center.store.finish(preview_id, "succeeded", "预演完成")
    first = center.temp_import_view(preview_id)
    assert first["groups"][0]["candidates"][0]["id"] == 535167
    assert first["groups"][0]["selected"] is False
    assert not center.pipeline.subscription_repo.fetch_all()
    choices = {"groups": [{"groupId": first["groups"][0]["groupId"], "tmdbId": 535167,
                           "kind": "movie", "category": "电影"}], "overrides": []}
    reviewed = asyncio.run(center.prepare_temp_import(
        preview_id=preview_id, revision=first["revision"], choices=choices,
    ))
    assert reviewed["items"][0]["status"] == "ready"
    assert reviewed["items"][0]["plan"]["cloudPath"].startswith(
        "/Media/电影/流浪地球 (2019) {tmdb-535167}/",
    )
    assert not center.pipeline.subscription_repo.fetch_all()
    assert not drive.deleted and not drive.moved


def test_manual_movie_confidence_requires_unique_title_year_and_single_video():
    from app.services.temp_import import confident_movie_match

    candidate = {"id": 535167, "title": "流浪地球", "kind": "movie", "exact": True,
                 "year": 2019, "releaseDate": "2019-02-05"}
    group = {"folder": "电影/流浪地球 (2019)", "kind": "movie", "fileCount": 1,
             "candidates": [candidate]}
    assert confident_movie_match(group) == candidate
    assert confident_movie_match({**group, "folder": "电影/流浪地球"}) is None
    assert confident_movie_match({**group, "fileCount": 2}) is None
    assert confident_movie_match({**group, "candidates": [candidate, {**candidate, "id": 2}]}) is None
    assert confident_movie_match({**group, "candidates": [{**candidate, "year": 2020}]}) is None
    assert confident_movie_match({**group, "candidates": [{**candidate, "releaseDate": None}]}) is None


def test_manual_movie_exact_year_auto_plans_without_cloud_writes(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球.2019.2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = SimpleNamespace(
        search_movie=AsyncMock(return_value=[TMDBCandidate(
            535167, "流浪地球", None, 2019, None, [], "zh", release_date="2019-02-05",
        )]),
        media_details=AsyncMock(),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    view = center.temp_import_view(preview_id)
    assert view["groups"][0]["matchSource"] == "exact_year"
    assert view["groups"][0]["needsReview"] is False
    assert view["readyCount"] == 1
    assert view["items"][0]["plan"]["cloudPath"].startswith("/Media/电影/流浪地球 (2019)")
    assert len(view["choices"]["groups"]) == 1
    assert not center.pipeline.tmdb.media_details.await_count
    assert not drive.deleted and not drive.moved
    assert not center.pipeline.subscription_repo.fetch_all()
    center.store.finish(preview_id, "succeeded", "预演完成")
    second_id = center.enqueue_temp_import_preview(carry_from=preview_id)["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(second_id)))
    second = center.temp_import_view(second_id)
    assert second["groups"][0]["matchSource"] == "exact_year"
    assert second["choices"] == view["choices"]


def test_manual_rescan_carries_reviewed_choice_when_file_ids_match(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球.2019.2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    center.pipeline.tmdb = SimpleNamespace(
        search_movie=AsyncMock(return_value=[TMDBCandidate(
            535167, "流浪地球", None, 2019, None, [], "zh", release_date="2019-02-05",
        )]),
        media_details=AsyncMock(return_value={"id": 2, "title": "流浪地球", "releaseDate": "2019-02-05"}),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    first_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(first_id)))
    center.store.finish(first_id, "succeeded", "预演完成")
    first = center.temp_import_view(first_id)
    choice = {"groups": [{"groupId": first["groups"][0]["groupId"],
                           "tmdbId": 2, "kind": "movie", "category": "电影"}], "overrides": []}
    asyncio.run(center.prepare_temp_import(preview_id=first_id, revision=first["revision"], choices=choice))
    second_id = center.enqueue_temp_import_preview(carry_from=first_id)["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(second_id)))
    second = center.temp_import_view(second_id)
    assert second["choices"] == choice
    assert second["groups"][0]["matchSource"] == "manual"
    assert second["groups"][0]["tmdbId"] == 2
    assert not drive.deleted and not drive.moved


@pytest.mark.parametrize("incoming_quality, expected_recycled", [
    ("720p", "incoming"), ("2160p", "library"),
])
def test_manual_preview_blocks_any_same_episode(tmp_path, incoming_quality, expected_recycled):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/九门 第1季"
    incoming = folder + f"/九门.S01E01.{incoming_quality}.mp4"
    media_root, tree, _ = _nine_gates_library(
        tmp_path, connection,
        {root: [_cloud(folder, directory=True)], folder: [_cloud(incoming, size=100)]},
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    center.pipeline.tmdb = None
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    item = center.temp_import_view(preview_id)["items"][0]
    assert item["status"] == "unresolved"
    assert not item.get("recycle")
    assert not drive.deleted and not drive.moved
    assert drive.tree[folder][0].path == incoming
    assert len(drive.tree[NINE_GATES_SEASON]) == 1


@pytest.mark.parametrize("lost", [None, "rename", "move"])
def test_manual_movie_apply_moves_once_and_writes_strm(tmp_path, lost):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球 2019 2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    local_root = tmp_path / "media"
    local_root.mkdir(exist_ok=True)
    center = _cleanup_center(connection, drive, media_root=local_root)
    center.pipeline.config.redirectBaseURL = "http://192.168.0.4:11580"
    center.pipeline.tmdb = SimpleNamespace(
        search_tv=AsyncMock(return_value=[]),
        search_movie=AsyncMock(return_value=[TMDBCandidate(535167, "流浪地球", None, 2019, None, [], "zh")]),
        media_details=AsyncMock(return_value={"id": 535167, "title": "流浪地球", "releaseDate": "2019-02-05"}),
    )
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    center._metadata_scrape = AsyncMock()
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    center.store.finish(preview_id, "succeeded", "预演完成")
    first = center.temp_import_view(preview_id)
    choices = {"groups": [{"groupId": first["groups"][0]["groupId"], "tmdbId": 535167,
                           "kind": "movie", "category": "电影"}], "overrides": []}
    reviewed = asyncio.run(center.prepare_temp_import(
        preview_id=preview_id, revision=first["revision"], choices=choices,
    ))
    apply_id = center.enqueue_temp_import_apply(preview_id, reviewed["revision"], choices)["jobId"]
    if lost:
        rpc_name = f"{lost}_file" if lost == "rename" else "move_file_id"
        rpc = getattr(drive, rpc_name)

        async def reply_lost(*args):
            await rpc(*args)
            raise TimeoutError("response lost")

        setattr(drive, rpc_name, reply_lost)
        with pytest.raises(RuntimeError, match="已保留逐项结果"):
            asyncio.run(center._temp_import_apply(center.store.get(apply_id)))
        assert not list(local_root.rglob("*.strm"))
        op = connection.execute("SELECT state FROM cloud_operation WHERE action=?", (lost,)).fetchone()
        assert op["state"] == "submitting"
        setattr(drive, rpc_name, rpc)
    asyncio.run(center._temp_import_apply(center.store.get(apply_id)))
    actual = center.temp_import_view(preview_id)["items"][0]["result"]
    assert actual["status"] == "moved"
    assert len(drive.renamed) == len(drive.moved) == 1
    assert {record["state"] for record in connection.execute("SELECT state FROM cloud_operation")} == {"verified"}
    local = (local_root / actual["actualPath"].removeprefix("/Media/")).with_suffix(".strm")
    assert local.exists()
    assert parse_redirect_url(local.read_text()) is not None
    # A restart/retry uses the saved file ID and never moves or deletes twice.
    asyncio.run(center._temp_import_apply(center.store.get(apply_id)))
    assert len(drive.moved) == 1


def test_manual_better_episode_preserves_existing_asset(tmp_path):
    connection = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/九门 第1季"
    incoming = folder + "/九门.S01E01.2160p.mp4"
    old_name = "九门.2026.S01E01.第1集.1080p.mp4"
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {root: [_cloud(folder, directory=True)], folder: [_cloud(incoming, size=200)]},
        library_file={"name": old_name, "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    center.pipeline.config.redirectBaseURL = "http://192.168.0.4:11580"
    center.pipeline.tmdb = None
    center.pipeline.season_aliases = SimpleNamespace(applied_map=lambda *_: {})
    center._metadata_scrape = AsyncMock()
    preview_id = center.enqueue_temp_import_preview()["jobId"]
    asyncio.run(center._temp_import_preview(center.store.get(preview_id)))
    center.store.finish(preview_id, "succeeded", "预演完成")
    reviewed = center.temp_import_view(preview_id)
    assert not reviewed["items"][0]["recycle"]
    assert reviewed["items"][0]["status"] == "unresolved"
    assert not drive.deleted and not drive.moved
    assert center.pipeline.store.get_task(task_id)["cloud_path"] == f"{NINE_GATES_SEASON}/{old_name}"
    old_local = media_root / "剧集" / "九门 (2026) {tmdb-271016}" / "Season 1" / old_name
    assert old_local.with_suffix(".strm").exists()


NINE_GATES = {
    "id": "sub-nine-gates", "title": "九门", "tmdb_id": 271016,
    "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
    "category": "剧集", "first_air_date": "2026-01-01",
}
NINE_GATES_SEASON = "/Media/剧集/九门 (2026) {tmdb-271016}/Season 1"


def _nine_gates_library(tmp_path, connection, drive_tree, *, library_file=None):
    """媒体库本地根目录 + 九门订阅，可选地在库里放一份 S01E01。"""

    media_root = tmp_path / "media"
    season = media_root / "剧集" / "九门 (2026) {tmdb-271016}" / "Season 1"
    season.mkdir(parents=True, exist_ok=True)
    SubscriptionRepo(connection).add(NINE_GATES)
    tree = {
        "/Media/剧集/九门 (2026) {tmdb-271016}": [_cloud(NINE_GATES_SEASON, directory=True)],
        NINE_GATES_SEASON: [],
        **drive_tree,
    }
    task_id = None
    if library_file:
        cloud_path = f"{NINE_GATES_SEASON}/{library_file['name']}"
        tree[NINE_GATES_SEASON] = [
            _cloud(cloud_path, pickcode="old-pc", size=library_file["size"])
        ]
        (season / library_file["name"]).with_suffix(".strm").write_text("old", encoding="utf-8")
        (season / library_file["name"]).with_suffix(".nfo").write_text("<nfo/>", encoding="utf-8")
        store = configured_store(connection)
        task, _ = store.create_task(NINE_GATES, 1, 1)
        store.set_fields(
            task["id"], state="completed", cloud_path=cloud_path,
            cloud_file_id=cloud_path, pickcode="old-pc",
        )
        task_id = task["id"]
    return media_root, tree, task_id


def test_unmanaged_directories_are_never_swept(tmp_path):
    """整理搬走文件后剩下的空壳要删掉，还装着东西的一个都不能动。"""

    connection = database(tmp_path)
    drive = _TempDrive({
        "/MediaTemp": [
            _cloud("/MediaTemp/搬空了", directory=True),
            _cloud("/MediaTemp/还在下", directory=True),
            _cloud("/MediaTemp/只剩空目录", directory=True),
            _cloud("/MediaTemp/散落的.mp4"),
        ],
        "/MediaTemp/搬空了": [],
        "/MediaTemp/还在下": [_cloud("/MediaTemp/还在下/片子.mp4")],
        "/MediaTemp/只剩空目录": [_cloud("/MediaTemp/只剩空目录/Season 1", directory=True)],
        "/MediaTemp/只剩空目录/Season 1": [],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    (tmp_path / "media").mkdir(exist_ok=True)
    job_id = _run_temp_organize(center)

    assert drive.deleted == []
    detail = center.store.events(job_id)[-1]["detail"]
    # 没有订阅认领得了它们，两个视频原样留下。
    assert "保留 2 个认不出的视频" in detail
    assert "删除 0 个空文件夹" in detail
    connection.close()


def test_a_directory_that_did_not_answer_is_not_taken_for_an_empty_one(tmp_path):
    """115 没答上来不等于里面是空的——读不到就整轮不做，一个文件都不碰。"""

    connection = database(tmp_path)
    drive = _TempDrive(
        {"/MediaTemp": [_cloud("/MediaTemp/读不到", directory=True)]},
        failing={"/MediaTemp/读不到"},
    )
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    (tmp_path / "media").mkdir(exist_ok=True)
    job_id = center.enqueue_temp_organize()["jobId"]
    with pytest.raises(RuntimeError, match="目录读取失败"):
        asyncio.run(center._temp_organize(center.store.get(job_id)))
    assert drive.deleted == []
    connection.close()


def test_the_sweep_needs_a_temp_directory_to_sweep(tmp_path):
    connection = database(tmp_path)
    center = _cleanup_center(connection, _TempDrive({}), temp_dir="")
    job_id = center.enqueue_temp_organize()["jobId"]
    with pytest.raises(RuntimeError, match="115 临时目录"):
        asyncio.run(center._temp_organize(center.store.get(job_id)))
    connection.close()


def test_inferior_leftover_and_library_are_both_preserved(tmp_path):
    """库里已有同集且不比它差——删残留，库里那份一个字节都不动。"""

    connection = database(tmp_path)
    leftover = "/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.720p.mp4"
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [_cloud(leftover, size=50)],
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    job_id = _run_temp_organize(center)

    assert not drive.deleted
    library = f"{NINE_GATES_SEASON}/九门.2026.S01E01.第1集.1080p.mp4"
    assert library not in drive.deleted
    assert [item.path for item in drive.tree[NINE_GATES_SEASON]] == [library]
    # 库里那份还在，指着它的任务和 STRM 也就不该被动过。
    assert configured_store(connection).get_task(task_id)["cloud_path"] == library
    season = media_root / "剧集" / "九门 (2026) {tmdb-271016}" / "Season 1"
    assert (season / "九门.2026.S01E01.第1集.1080p.strm").exists()
    assert "已有版本跳过 1 个" in center.store.events(job_id)[-1]["detail"]
    connection.close()


def test_better_leftover_cannot_replace_library_or_repoint_task(tmp_path):
    """残留画质更好就顶替入库，任务指向、STRM 和 NFO 一起跟着修好。"""

    connection = database(tmp_path)
    leftover = "/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.2160p.10bit.mkv"
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [_cloud(leftover, pickcode="new-pc", size=200)],
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    _run_temp_organize(center)

    old = f"{NINE_GATES_SEASON}/九门.2026.S01E01.第1集.1080p.mp4"
    assert not drive.deleted and not drive.moved
    assert [item.path for item in drive.tree[NINE_GATES_SEASON]] == [old]
    task = configured_store(connection).get_task(task_id)
    assert task["cloud_path"] == old and task["pickcode"] == "old-pc"
    assert task["state"] == "completed"
    season = media_root / "剧集" / "九门 (2026) {tmdb-271016}" / "Season 1"
    assert (season / "九门.2026.S01E01.第1集.1080p.strm").read_text()=="old"
    assert (season / "九门.2026.S01E01.第1集.1080p.nfo").exists()
    connection.close()


def test_the_organizer_reports_skipped_existing_assets(tmp_path):
    """整理临时目录一次能删掉几十个文件，事后只有事件可查。

    作业时间线上原来只有「已处理 3/12 个文件」和一个总数，谁被删了、凭什么删
    的一概没有。任务那一侧同样：卡片上的路径悄悄换了一个文件，事件里只说
    「同集只留画质更优的一份」。
    """

    connection = database(tmp_path)
    leftover = "/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.2160p.10bit.mkv"
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [_cloud(leftover, pickcode="new-pc", size=200)],
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    job_id = _run_temp_organize(center)

    assert "已有版本跳过 1 个" in center.store.events(job_id)[-1]["detail"]
    assert not drive.deleted and not drive.moved
    assert configured_store(connection).get_task(task_id)["pickcode"]=="old-pc"
    connection.close()


def test_a_preview_says_what_it_would_do_and_then_does_none_of_it(tmp_path):
    """这条作业会删文件，所以「先看一眼」得是一条真的路。

    预演跑完整的认领、集号和去重判定，但一个字节都不写。判定用的是同一段
    代码，所以它报的和真跑一遍做的必须对得上——这里就跑两遍来验。
    """

    connection = database(tmp_path)
    leftover = "/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.2160p.10bit.mkv"
    stray = "/MediaTemp/九门 (2026)/更多资源.txt"
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [
                _cloud(leftover, pickcode="new-pc", size=200),
                _cloud(stray),
            ],
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    store = configured_store(connection)
    season = media_root / "剧集" / "九门 (2026) {tmdb-271016}" / "Season 1"
    library = f"{NINE_GATES_SEASON}/九门.2026.S01E01.第1集.1080p.mp4"

    job_id = _run_temp_organize(center, preview=True)

    # 云端、媒体盘、任务表、作业队列——一处都不许动。
    assert drive.deleted == []
    assert [item.path for item in drive.tree[NINE_GATES_SEASON]] == [library]
    assert store.get_task(task_id)["cloud_path"] == library
    assert (season / "九门.2026.S01E01.第1集.1080p.strm").exists()
    assert connection.execute(
        "SELECT COUNT(*) FROM job_run WHERE id != ?", (job_id,)
    ).fetchone()[0] == 0

    summary = center.store.events(job_id)[-1]["detail"]
    assert summary.startswith("预演：将入库 0 个，已有版本跳过 1 个，杂项保留 1 个")
    assert "本次没有动过任何文件" in summary
    _run_temp_organize(center)
    assert not drive.deleted and not drive.moved
    assert store.get_task(task_id)["cloud_path"] == library
    connection.close()


def test_scheduled_organize_recovers_the_same_move_across_jobs_without_replay(tmp_path, monkeypatch):
    connection = database(tmp_path)
    parent = "/MediaTemp/九门 (2026)"
    file = _cloud(parent + "/九门.2026.S01E02.第2集.1080p.mp4", size=100)
    from copy import copy
    stale = copy(file)
    media_root, tree, _ = _nine_gates_library(
        tmp_path, connection,
        {"/MediaTemp": [_cloud(parent, directory=True)], parent: [file]},
    )
    drive = _TempDrive(tree)
    original_move = drive.move_file_id
    original_list = drive.list
    delayed = True

    async def move(fid, cid):
        await original_move(fid, cid)
        raise TimeoutError("response lost")

    async def browse(path, **kwargs):
        if delayed and drive.moved:
            if path == parent:
                return [stale]
            if path == NINE_GATES_SEASON:
                return []
        return await original_list(path, **kwargs)

    drive.move_file_id = move
    drive.list = browse
    center = _cleanup_center(connection, drive, media_root=media_root)
    first_jobs = []
    for _ in range(2):
        job_id = center.enqueue_temp_organize()["jobId"]
        with pytest.raises(RuntimeError, match="处理失败"):
            asyncio.run(center._temp_organize(center.store.get(job_id)))
        center.store.finish(job_id, "failed", "原整理请求待核对")
        first_jobs.append(job_id)
    assert first_jobs[0] != first_jobs[1]
    assert len(drive.moved) == 1
    assert connection.execute("SELECT state FROM cloud_operation WHERE action='move'").fetchone()[0] == "submitting"
    assert not connection.execute("SELECT 1 FROM job_run WHERE kind='strm_generate'").fetchone()
    delayed = False
    next_job = center.enqueue_temp_organize()["jobId"]
    with monkeypatch.context() as boundary:
        boundary.setattr(center, "enqueue_strm_generate", Mock(side_effect=RuntimeError("enqueue interrupted")))
        with pytest.raises(RuntimeError, match="enqueue interrupted"):
            asyncio.run(center._temp_organize(center.store.get(next_job)))
    center.store.finish(next_job, "failed", "尚未安排本地交付")
    assert connection.execute("SELECT state FROM organize_plan WHERE intent='temp_organize'").fetchone()[0] == "ready_delivery"
    assert not connection.execute("SELECT 1 FROM job_run WHERE kind='strm_generate'").fetchone()
    _run_temp_organize(center)
    assert len(drive.moved) == 1 and not drive.deleted
    assert connection.execute("SELECT state FROM cloud_operation WHERE action='move'").fetchone()[0] == "verified"
    assert connection.execute("SELECT state FROM organize_plan WHERE intent='temp_organize'").fetchone()[0] == "complete"
    assert connection.execute("SELECT count(*) FROM job_run WHERE kind='strm_generate'").fetchone()[0] == 1


def test_an_episode_the_library_lacks_is_organized_and_queued_for_strm(tmp_path):
    """库里缺这一集就直接补进去，STRM、刮削和 Emby 同步跟着排出来。"""

    connection = database(tmp_path)
    leftover = "/MediaTemp/九门 (2026)/九门.2026.S01E02.第2集.1080p.mp4"
    media_root, tree, _ = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [_cloud(leftover, size=100)],
        },
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    job_id = _run_temp_organize(center)

    assert [item.path for item in drive.tree[NINE_GATES_SEASON]] == [
        f"{NINE_GATES_SEASON}/九门.2026.S01E02.第2集.1080p.mp4"
    ]
    assert not drive.deleted
    follow_ups = {
        row["kind"]: row for row in connection.execute(
            "SELECT * FROM job_run WHERE id != ?", (job_id,)
        ).fetchall()
    }
    # No local file changed yet; the follow-up writers create the durable scan duty.
    assert set(follow_ups) == {"strm_generate", "metadata_scrape"}
    assert _json(follow_ups["strm_generate"]["metadata_json"])["subpath"] == (
        "剧集/九门 (2026) {tmdb-271016}"
    )
    assert "入库 1 个" in center.store.events(job_id)[-1]["detail"]
    connection.close()


def test_a_stranger_in_the_folder_is_left_alone_and_reported(tmp_path):
    """接收目录是按订阅命名的，可包里混进来的别家剧集不因此就归这部剧。"""

    connection = database(tmp_path)
    stranger = "/MediaTemp/九门 (2026) {tmdb-271016}/一念永恆.2020.S01E173.mp4"
    media_root, tree, _ = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [
                _cloud("/MediaTemp/九门 (2026) {tmdb-271016}", directory=True),
            ],
            "/MediaTemp/九门 (2026) {tmdb-271016}": [_cloud(stranger, size=100)],
        },
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    job_id = _run_temp_organize(center)

    assert drive.deleted == []
    assert drive.tree[NINE_GATES_SEASON] == []
    details = [event["detail"] for event in center.store.events(job_id)]
    assert any("一念永恆.2020.S01E173.mp4" in detail for detail in details)
    connection.close()


def test_unowned_files_and_subtitles_stay(tmp_path):
    """广告和缩略图直接进回收站；字幕整理从来不搬，删了就配不回去，留下并报告。"""

    connection = database(tmp_path)
    drive = _TempDrive({
        "/MediaTemp": [_cloud("/MediaTemp/杂物", directory=True)],
        "/MediaTemp/杂物": [
            _cloud("/MediaTemp/杂物/更多资源.txt"),
            _cloud("/MediaTemp/杂物/封面.jpg"),
            _cloud("/MediaTemp/杂物/第01集.ass"),
            _cloud("/MediaTemp/杂物/第01集.srt"),
        ],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    (tmp_path / "media").mkdir(exist_ok=True)
    job_id = _run_temp_organize(center)

    assert not drive.deleted
    detail = center.store.events(job_id)[-1]["detail"]
    assert "杂项保留 2 个" in detail
    assert "2 个字幕" in detail
    connection.close()


def test_a_receive_still_in_flight_keeps_its_files(tmp_path):
    """转存还没跑完，它收进来的文件就还有主，这一轮一个都不许碰。"""

    connection = database(tmp_path)
    incoming = "/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.720p.mp4"
    media_root, tree, _ = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud("/MediaTemp/九门 (2026)", directory=True)],
            "/MediaTemp/九门 (2026)": [
                _cloud(incoming, size=50),
                _cloud("/MediaTemp/九门 (2026)/说明.txt"),
            ],
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    with connection:
        connection.execute(
            """INSERT INTO transfer_job
               (id, url, url_hash, drive_id, target_dir, transfer_type, state,
                created_at, updated_at)
               VALUES ('t1', 'https://115.com/s/x', 'h1', 'drive-a',
                       '/MediaTemp/九门 (2026)', 'share', 'polling', ?, ?)""",
            (iso(), iso()),
        )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    job_id = _run_temp_organize(center)

    assert drive.deleted == []
    assert "2 个文件仍有任务在用" in center.store.events(job_id)[-1]["detail"]
    connection.close()


@pytest.mark.parametrize("receive_state,failure_code", [
    ("completed", "file_not_matched"),
    ("failed", "transfer_timeout"),
])
def test_temp_cleanup_preserves_recovery_evidence(tmp_path, receive_state, failure_code):
    connection = database(tmp_path)
    folder = "/MediaTemp/九门 (2026)"
    incoming = folder + "/九门.2026.S01E01.第1集.720p.mp4"
    unused = "/MediaTemp/空目录"
    entries = [_cloud(incoming, size=50)] if receive_state == "completed" else []
    media_root, tree, task_id = _nine_gates_library(
        tmp_path, connection,
        {
            "/MediaTemp": [_cloud(folder, directory=True), _cloud(unused, directory=True)],
            folder: entries,
        },
        library_file={"name": "九门.2026.S01E01.第1集.1080p.mp4", "size": 100},
    )
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    store = configured_store(connection)
    transfer = store.find_or_create_transfer(task_id, "https://115.com/s/pack", "drive-a", folder)
    store.update_transfer(
        transfer["id"], state=receive_state,
        discovered_files=[{"id": incoming, "name": entries[0].name}] if entries else [],
    )
    store.set_fields(
        task_id, state="failed", failure_stage="transfer", failure_code=failure_code,
        cloud_path=None, cloud_file_id=None,
    )
    _run_temp_organize(center)
    assert unused not in drive.deleted and not drive.deleted
    assert not drive.moved

    store.set_fields(task_id, state="cancelled")
    _run_temp_organize(center)
    assert folder not in drive.deleted
    connection.close()


def test_the_run_stops_at_the_write_budget_and_says_so(tmp_path):
    """115 的写限速摆在那里，一轮做不完就停下说清楚，下一轮接着来。"""

    connection = database(tmp_path)
    drive = _TempDrive({
        "/MediaTemp": [_cloud("/MediaTemp/杂物", directory=True)],
        "/MediaTemp/杂物": [_cloud("/MediaTemp/杂物/更多资源.txt")],
    })
    center = _cleanup_center(connection, drive, media_root=tmp_path / "media")
    (tmp_path / "media").mkdir(exist_ok=True)
    center.TEMP_ORGANIZE_MAX_WRITES = 0
    job_id = _run_temp_organize(center)

    assert drive.deleted == []
    assert "本次未走完" in center.store.events(job_id)[-1]["detail"]
    connection.close()


def test_strm_generate_previews_the_cloud_tree_and_records_orphans(tmp_path):
    connection = database(tmp_path)
    season_cloud = "/Media/剧集/某剧/Season 1"
    media_root, center = _generate_center(tmp_path, connection, {
        "/Media": [_cloud("/Media/剧集", directory=True)],
        "/Media/剧集": [_cloud("/Media/剧集/某剧", directory=True)],
        "/Media/剧集/某剧": [_cloud(f"{season_cloud}", directory=True)],
        season_cloud: [
            _cloud(f"{season_cloud}/S01E01.mkv", pickcode="p1"),
            _cloud(f"{season_cloud}/S01E02.mkv", pickcode="p2"),
        ],
    })
    season = media_root / "剧集" / "某剧" / "Season 1"
    (season / "S01E01.strm").write_text(
        build_strm_url("https://media.example.com", f"{season_cloud}/S01E01.mkv",
                       "p1", "drive-a"),
        encoding="utf-8",
    )
    orphan = season / "S01E99.strm"
    orphan.write_text(
        build_strm_url("https://media.example.com", f"{season_cloud}/S01E99.mkv",
                       "p99", "drive-a"),
        encoding="utf-8",
    )

    job_id = center.enqueue_strm_generate()["jobId"]
    asyncio.run(center._strm_generate(center.store.get(job_id)))

    # 预览只报数，一个媒体文件都不写。
    assert not (season / "S01E02.strm").exists()
    assert orphan.exists()
    detail = center.store.events(job_id)[-1]["detail"]
    assert "一致 1 个" in detail and "缺失 1 个" in detail and "本地孤儿 1 个" in detail

    listed = StrmOrphanRepo(connection).fetch_all()
    assert [row["path"] for row in listed] == [str(orphan)]
    assert listed[0]["cloud_path"] == f"{season_cloud}/S01E99.mkv"
    connection.close()


def test_strm_generate_aborts_when_the_cloud_folder_looks_empty(tmp_path):
    """空的云端目录多半是没读到，而不是真的没有——绝不能据此生成孤儿清单。"""
    connection = database(tmp_path)
    media_root, center = _generate_center(tmp_path, connection, {"/Media": []})
    stale = media_root / "剧集" / "某剧" / "Season 1" / "S01E01.strm"
    stale.write_text("http://x/redirect?path=%2Fa.mkv&pickcode=p", encoding="utf-8")

    job_id = center.enqueue_strm_generate()["jobId"]
    with pytest.raises(RuntimeError, match="已中止"):
        asyncio.run(center._strm_generate(center.store.get(job_id)))
    assert StrmOrphanRepo(connection).fetch_all() == []
    connection.close()


def test_strm_generate_runs_in_the_system_lane_and_deduplicates(tmp_path):
    connection = database(tmp_path)
    _, center = _generate_center(tmp_path, connection, {})
    assert "strm_generate" in LANE_KINDS["system"]
    first = center.enqueue_strm_generate()
    second = center.enqueue_strm_generate()
    assert second["jobId"] == first["jobId"]
    assert second["deduplicated"] is True
    connection.close()


@pytest.mark.parametrize("base_url", ["", "http://127.0.0.1:11580"])
def test_strm_rebuild_refuses_to_write_an_unreachable_address(tmp_path, base_url):
    connection = database(tmp_path)
    media_root, center = _rebuild_center(tmp_path, connection, base_url)
    target = media_root / "电影" / "测试电影.strm"
    original = "http://127.0.0.1:11580/redirect?path=%2Fa.mkv&pickcode=pick"
    target.write_text(original, encoding="utf-8")

    job_id = center.enqueue_strm_rebuild()["jobId"]
    with pytest.raises(RuntimeError):
        asyncio.run(center._strm_rebuild(center.store.get(job_id)))
    assert target.read_text(encoding="utf-8") == original


class ScrapeTMDB:
    """只回详情，不回图：作业层的测试不该依赖网络形状。"""

    def __init__(self):
        self.calls = []

    async def media_details(self, kind, tmdb_id):
        self.calls.append((kind, int(tmdb_id)))
        return {
            "id": int(tmdb_id), "mediaType": kind, "title": f"标题{tmdb_id}",
            "overview": "简介", "releaseDate": "2024-08-15",
            "genres": [], "posterPath": None, "backdropPath": None,
        }


def _scrape_center(tmp_path, connection, *, tmdb=True):
    media_root = tmp_path / "media"
    targets = [
        {"tmdbId":259537,"kind":"tv","dir":str(media_root/"剧集"/"剑来 (2024) {tmdb-259537}")},
        {"tmdbId":438631,"kind":"movie","dir":str(media_root/"电影"/"沙丘 (2021) {tmdb-438631}")},
    ]
    for target in targets:
        Path(target["dir"]).mkdir(parents=True, exist_ok=True)
    scans = []
    inventory = SimpleNamespace(scrape_targets_async=AsyncMock(return_value=targets))
    from app.application.asset_inventory import register_root
    root = register_root(connection, media_root, initialize_marker=True, mount_confirmed=True)
    pipeline = SimpleNamespace(config=SimpleNamespace(localMediaRoot=str(media_root),
        inventory={"source":"filesystem", "rootId":root["id"], "bindingVersion":1}),
        tmdb=ScrapeTMDB() if tmdb else None, snapshots=inventory)
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    center.asset_catalog = SimpleNamespace(enqueue_scan=lambda *args, **kwargs: scans.append(args) or {"jobId":"fixture-scan"})
    return media_root, center, scans










def test_metadata_scrape_collapses_one_series_worth_of_episodes_into_one_job(tmp_path):
    connection = database(tmp_path)
    _media_root, center, _refreshes = _scrape_center(tmp_path, connection)

    first = center.enqueue_metadata_scrape(tmdb_id=259537, kind="tv", source="pipeline")
    second = center.enqueue_metadata_scrape(tmdb_id=259537, kind="tv", source="pipeline")
    assert second["deduplicated"] is True
    assert second["jobId"] == first["jobId"]

    # 同一个 ID 落在不同类型上是两个条目，全库补扫又是另一件事。
    assert center.enqueue_metadata_scrape(
        tmdb_id=259537, kind="movie")["deduplicated"] is False
    assert center.enqueue_metadata_scrape()["deduplicated"] is False
    connection.close()


def test_metadata_scrape_reports_why_it_cannot_run(tmp_path):
    connection = database(tmp_path)
    _media_root, center, _refreshes = _scrape_center(tmp_path, connection, tmdb=False)
    job_id = center.enqueue_metadata_scrape()["jobId"]
    with pytest.raises(RuntimeError, match="TMDB API Key"):
        asyncio.run(center._metadata_scrape(center.store.get(job_id)))

    center.pipeline.tmdb = ScrapeTMDB()
    center.pipeline.config.localMediaRoot = str(tmp_path / "missing")
    with pytest.raises(ValueError, match="绑定已变化"):
        asyncio.run(center._metadata_scrape(center.store.get(job_id)))
    center.pipeline.config.localMediaRoot = str(_media_root)
    _media_root.rename(tmp_path / "offlined")
    with pytest.raises(RuntimeError, match="本地根目录"):
        asyncio.run(center._metadata_scrape(center.store.get(job_id)))
    connection.close()


def test_metadata_scrape_surfaces_per_item_failures(tmp_path):
    connection = database(tmp_path)
    _media_root, center, refreshes = _scrape_center(tmp_path, connection)

    async def broken(_kind, _tmdb_id):
        raise RuntimeError("TMDB 拒绝了请求")

    center.pipeline.tmdb.media_details = broken
    job_id = center.enqueue_metadata_scrape()["jobId"]
    with pytest.raises(RuntimeError, match="2 个条目刮削失败"):
        asyncio.run(center._metadata_scrape(center.store.get(job_id)))
    # Both metadata requests failed before any file changed; no refresh duty is manufactured.
    assert not refreshes
    assert not connection.execute("SELECT 1 FROM local_mutation_intent").fetchone()
    connection.close()


def test_metadata_scrape_preserves_partial_writes_and_refreshes_before_error(tmp_path):
    connection = database(tmp_path)
    _media_root, center, refreshes = _scrape_center(tmp_path, connection)
    original = center.pipeline.tmdb.media_details

    async def partly_broken(kind, tmdb_id):
        if kind == 'tv':
            raise RuntimeError('TMDB 拒绝了请求')
        return await original(kind, tmdb_id)

    center.pipeline.tmdb.media_details = partly_broken
    job_id = center.enqueue_metadata_scrape()['jobId']
    with pytest.raises(RuntimeError, match='1 个条目刮削失败'):
        asyncio.run(center._metadata_scrape(center.store.get(job_id)))
    assert refreshes
    assert connection.execute("SELECT COUNT(*) FROM local_mutation_intent WHERE state='applied'").fetchone()[0] == 1
    connection.close()


class StatusTMDB:
    """只答播出状态的 TMDB：``statuses`` 里没有的剧就当它在对面查不到。"""

    def __init__(self, statuses):
        self.statuses = statuses
        self.calls = []

    async def media_details(self, kind, tmdb_id):
        self.calls.append((kind, int(tmdb_id)))
        if int(tmdb_id) not in self.statuses:
            raise RuntimeError("TMDB 上没有这部剧")
        return {"id": int(tmdb_id), "status": self.statuses[int(tmdb_id)]}


def _status_center(connection, statuses):
    snapshots = EpisodeCache(connection)
    snapshots.replace_emby_snapshot("s1", [
        {"library_id": "lib-tv", "emby_item_id": "e1", "tmdb_id": 100,
         "title": "完结的", "kind": "tv"},
        {"library_id": "lib-tv", "emby_item_id": "e2", "tmdb_id": 101,
         "title": "还在追的", "kind": "tv"},
        {"library_id": "lib-movie", "emby_item_id": "e3", "tmdb_id": 200,
         "title": "电影", "kind": "movie"},
    ], [])
    pipeline = SimpleNamespace(tmdb=StatusTMDB(statuses), snapshots=snapshots)
    return snapshots, JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())










def _mixed_generate_center(tmp_path, connection):
    """四种情形各一份：一致、地址过期、别的工具写的、本地根本没有。"""
    season_cloud = "/Media/剧集/某剧/Season 1"
    media_root, center = _generate_center(tmp_path, connection, {
        "/Media": [_cloud("/Media/剧集", directory=True)],
        "/Media/剧集": [_cloud("/Media/剧集/某剧", directory=True)],
        "/Media/剧集/某剧": [_cloud(season_cloud, directory=True)],
        season_cloud: [
            _cloud(f"{season_cloud}/S01E0{n}.mkv", pickcode=f"p{n}") for n in (1, 2, 3, 4)
        ],
    })
    season = media_root / "剧集" / "某剧" / "Season 1"
    def url(episode, pickcode):
        return build_strm_url(
            "https://media.example.com", f"{season_cloud}/S01E0{episode}.mkv",
            pickcode, "drive-a",
        )

    (season / "S01E01.strm").write_text(url(1, "p1"), encoding="utf-8")
    (season / "S01E02.strm").write_text(url(2, "stale"), encoding="utf-8")
    (season / "S01E03.strm").write_text(
        "http://127.0.0.1:1152/play115/abc", encoding="utf-8",
    )
    return season, center, url


def test_strm_generate_apply_leaves_another_tools_files_alone(tmp_path):
    """写入只修本服务写过的和压根没有的，别人的 STRM 不是它的。"""
    connection = database(tmp_path)
    season, center, url = _mixed_generate_center(tmp_path, connection)
    identical = (season / "S01E01.strm").stat().st_mtime_ns

    job_id = center.enqueue_strm_generate(mode="apply")["jobId"]
    asyncio.run(center._strm_generate(center.store.get(job_id)))

    assert (season / "S01E01.strm").stat().st_mtime_ns == identical
    assert (season / "S01E02.strm").read_text(encoding="utf-8") == url(2, "p2")
    assert (season / "S01E03.strm").read_text(encoding="utf-8") == \
        "http://127.0.0.1:1152/play115/abc"
    assert (season / "S01E04.strm").read_text(encoding="utf-8") == url(4, "p4")
    assert "本次写入 2 个" in center.store.events(job_id)[-1]["detail"]
    connection.close()


def test_strm_generate_takeover_claims_the_other_tools_files(tmp_path):
    connection = database(tmp_path)
    season, center, url = _mixed_generate_center(tmp_path, connection)

    job_id = center.enqueue_strm_generate(mode="takeover")["jobId"]
    asyncio.run(center._strm_generate(center.store.get(job_id)))

    assert (season / "S01E03.strm").read_text(encoding="utf-8") == url(3, "p3")
    assert "本次写入 3 个" in center.store.events(job_id)[-1]["detail"]
    connection.close()


def test_strm_generate_scope_does_not_shrink_the_orphan_list(tmp_path):
    """只跑了一个目录的那次，没资格改写整库的孤儿清单。"""
    connection = database(tmp_path)
    other_cloud = "/Media/剧集/别的剧/Season 1"
    season_cloud = "/Media/剧集/某剧/Season 1"
    media_root, center = _generate_center(tmp_path, connection, {
        "/Media": [_cloud("/Media/剧集", directory=True)],
        "/Media/剧集": [
            _cloud("/Media/剧集/某剧", directory=True),
            _cloud("/Media/剧集/别的剧", directory=True),
        ],
        "/Media/剧集/某剧": [_cloud(season_cloud, directory=True)],
        "/Media/剧集/别的剧": [_cloud(other_cloud, directory=True)],
        season_cloud: [_cloud(f"{season_cloud}/S01E01.mkv", pickcode="p1")],
        other_cloud: [_cloud(f"{other_cloud}/S01E01.mkv", pickcode="q1")],
    })
    outside = media_root / "剧集" / "别的剧" / "Season 1"
    outside.mkdir(parents=True, exist_ok=True)
    orphan = outside / "S01E99.strm"
    orphan.write_text(
        build_strm_url("https://media.example.com", f"{other_cloud}/S01E99.mkv",
                       "q99", "drive-a"),
        encoding="utf-8",
    )

    full = center.enqueue_strm_generate()["jobId"]
    asyncio.run(center._strm_generate(center.store.get(full)))
    assert [row["path"] for row in StrmOrphanRepo(connection).fetch_all()] == [str(orphan)]

    scoped = center.enqueue_strm_generate(mode="apply", subpath="剧集/某剧")["jobId"]
    job = center.store.get(scoped)
    assert job["target_id"] == "剧集/某剧"
    asyncio.run(center._strm_generate(job))

    assert [row["path"] for row in StrmOrphanRepo(connection).fetch_all()] == [str(orphan)]
    assert "/Media/剧集/某剧：" in center.store.events(scoped)[-1]["detail"]
    connection.close()


def test_strm_generate_rejects_an_unknown_mode(tmp_path):
    connection = database(tmp_path)
    _, center = _generate_center(tmp_path, connection, {})
    with pytest.raises(ValueError, match="unsupported generate mode"):
        center.enqueue_strm_generate(mode="delete-everything")
    connection.close()


def _cherry_pick_center(connection, walk, aliases=None):
    """A center whose only job is to read one hand-pasted pack."""

    class Client:
        def __init__(self):
            self.calls = []

        async def walk_share(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if kwargs.get("on_progress"):
                kwargs["on_progress"](1, 0)
            return walk

    client = Client()
    subscription = {
        "id": "sub-pack", "title": "吞噬星空", "original_title": "Swallowed Star",
        "aliases": "", "kind": "tv", "season": 1, "tmdb_id": 12345,
    }
    from app.episode_store import EpisodeCache
    from app.services.episode_identity import EpisodeIdentityStore
    from app.contracts.episode_identity import IndexEntry, NativeCoordinate, utc_stamp
    subscription.update(enabled=True, start_episode=1, category="动漫")
    SubscriptionRepo(connection).add(subscription)
    store = configured_store(connection)
    EpisodeCache(connection).record_subscription_schedule(12345, {1: 200}, 1, "Ended")
    if aliases:
        identities = EpisodeIdentityStore(connection)
        connection.execute("BEGIN IMMEDIATE")
        series = identities.register_series(12345)
        episode_id = identities.register_native(NativeCoordinate(12345, 1, 155))
        manifest = {"sources":[{"tmdbId":12345,"expectedSeasons":[1],"receivedSeasons":[1],
            "groupsComplete":True,"expectedEpisodeCounts":{"1":1},"receivedEpisodeCounts":{"1":1}}],
            "continuousComplete":True,"seasonalComplete":True}
        identities.publish(series, 0, [IndexEntry("seasonal",3,49,episode_id),IndexEntry("continuous",1,155,episode_id)], manifest=manifest, fetched_at=utc_stamp())
        connection.commit()
    gaps = []
    for number in ([155] if aliases else [85, 86]):
        task, _ = store.create_task(subscription, 1, number)
        store.set_fields(task["id"], state="waiting_resource")
        gaps.append({"taskId":task["id"],"season":1,"episode":number,"title":None})
    pipeline = SimpleNamespace(
        store=store, subscription_repo=SubscriptionRepo(connection),
        manual_pack_gaps=lambda subscription_id: gaps,
        titles=lambda item: ["吞噬星空", "Swallowed Star"],
        drive=lambda identifier: ({"id": identifier, "name": "115"}, client),
        default_drive=lambda: ({"id":"store-fixture","name":"115"},client),
    )
    return JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace()), client


def test_share_cherry_pick_runs_in_the_resources_lane_and_only_reads(tmp_path):
    connection = database(tmp_path)
    center, client = _cherry_pick_center(connection, {
        "files": [
            {"fileId": "f85", "name": "吞噬星空 第85集.mp4", "size": 900,
             "parents": ["吞噬星空 4K"]},
        ],
        "directoriesVisited": 3,
        "truncated": "directory_limit",
    })
    assert "share_cherry_pick" in LANE_KINDS["resources"]

    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    first = center.store.acquire_for_lane("resources")
    assert first["kind"] == "share_cherry_pick"
    asyncio.run(center._execute(first))

    preview = _json(center.store.get(job["jobId"])["metadata_json"])["preview"]
    assert preview["matchedCount"] == 1
    assert [row["status"] for row in preview["rows"]] == ["matched", "identity_review"]
    assert preview["rows"][0]["fileId"] == "f85"
    # 触顶要如实说，不能让一份不全的结果看起来是完整的。
    assert preview["truncated"] == "directory_limit"
    assert "结果可能不全" in preview["truncatedNote"]
    # 扫描只读不写：没有转存、没有候选、没有资源。
    assert connection.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0
    assert connection.execute(
        "SELECT COUNT(*) FROM resource_candidate"
    ).fetchone()[0] == 0
    assert len(client.calls) == 1
    connection.close()


def test_the_dialog_reads_the_scan_result_off_the_job_it_started(tmp_path):
    connection = database(tmp_path)
    center, _ = _cherry_pick_center(connection, {
        "files": [
            {"fileId": "f85", "name": "吞噬星空 第85集.mp4", "size": 900,
             "parents": ["吞噬星空 4K"]},
        ],
        "directoriesVisited": 2,
        "truncated": None,
    })
    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    asyncio.run(center._execute(center.store.acquire_for_lane("resources")))
    read_model = JobReadModel(connection, center.store, manual_pack_gaps=lambda identifier: center.pipeline.manual_pack_gaps(identifier))

    # 扫描还没收尾时，界面唯一能看的就是这行进度。
    running = read_model.pack_scan(job["jobId"], "sub-pack")
    assert running["state"] == "running"
    assert "个目录" in running["detail"]

    # 收尾是 worker 干的，补上它那一步，表格才算等到。
    center.store.finish(job["jobId"], "succeeded", "作业执行完成")
    result = read_model.pack_scan(job["jobId"], "sub-pack")
    assert result["state"] == "succeeded"
    assert result["preview"]["rows"][0]["fileId"] == "f85"
    # 一次扫描只属于开它的那条订阅，别的订阅问不出来。
    with pytest.raises(KeyError):
        read_model.pack_scan(job["jobId"], "sub-other")
    connection.close()


def test_a_pack_named_by_the_publishers_season_is_translated_before_matching(tmp_path):
    """缺集写 TMDB 坐标，包里的文件写发布组坐标，中间那道翻译得递进去。

    《一念永恒》的资源全是 ``S03E49`` 这种命名，而它的对照说发布组第 3 季就是
    TMDB 第 1 季的第 107 集起。不翻译的话这条路对它永远是「158 个缺集对上 0
    集」——一句听起来像「这个包没用」、其实是「这把尺子读不了这个包」的话。
    """

    connection = database(tmp_path)
    center, _ = _cherry_pick_center(
        connection,
        {
            "files": [
                {"fileId": "f155", "name": "吞噬星空 S03E49.mp4", "size": 900,
                 "parents": ["吞噬星空 4K"]},
            ],
            "directoriesVisited": 1,
            "truncated": None,
        },
        aliases={3: [{
            "publisher_episode_from": 1, "episode_span": 59,
            "tmdb_season": 1, "episode_offset": 106,
        }]},
    )
    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    asyncio.run(center._execute(center.store.acquire_for_lane("resources")))

    preview = json.loads(center.store.get(job["jobId"])["metadata_json"])["preview"]
    assert preview["matchedCount"] == 1
    assert preview["rows"][0]["fileId"] == "f155"
    connection.close()


def test_a_second_link_is_a_new_scan_but_the_same_link_deduplicates(tmp_path):
    connection = database(tmp_path)
    center, _ = _cherry_pick_center(connection, {
        "files": [], "directoriesVisited": 1, "truncated": None,
    })
    first = center.enqueue_share_scan("sub-pack", "https://115.com/s/one?password=1")
    again = center.enqueue_share_scan("sub-pack", "https://115.com/s/one?password=1")
    other = center.enqueue_share_scan("sub-pack", "https://115.com/s/two?password=2")
    assert again["jobId"] == first["jobId"]
    assert again["deduplicated"] is True
    assert other["jobId"] != first["jobId"]
    connection.close()


def test_a_pack_scan_without_missing_episodes_says_so_instead_of_reading_115(tmp_path):
    connection = database(tmp_path)
    center, client = _cherry_pick_center(connection, {
        "files": [], "directoriesVisited": 0, "truncated": None,
    })
    center.pipeline.manual_pack_gaps = lambda subscription_id: []
    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    with pytest.raises(_JobExecutionError):
        asyncio.run(center._share_cherry_pick(center.store.get(job["jobId"])))
    assert client.calls == []
    connection.close()


def test_operation_catalogue_covers_every_trigger_path_exactly_once(tmp_path):
    """目录表、排队分发、定时表三者不能漂移。

    「一个动作只有一条排队路径」这句话，靠的就是这三张表严格对齐：目录
    表里的每一条都要有排队实现，automation_schedule 里的每一行都要在目录
    表里标了 schedulable。任何一边先加一条，这里就红。
    """
    assert set(OPERATIONS_BY_ID) == set(JobCenter._OPERATION_ENQUEUE)
    assert len(OPERATIONS) == len(OPERATIONS_BY_ID), "id 有重复"
    for operation in OPERATIONS:
        assert operation.group in GROUPS, operation.id
        assert operation.kind in {
            kind for kinds in LANE_KINDS.values() for kind in kinds
        }, f"{operation.id} 的 kind 没有分配 lane"

    connection = database(tmp_path)
    scheduled = {
        row["id"] for row in connection.execute("SELECT id FROM automation_schedule")
    }
    assert scheduled == set(SCHEDULABLE_IDS)


def test_operation_last_run_separates_variants_of_the_same_kind(tmp_path):
    """同一个 kind 的两个变体不能互相认领「上次执行」。

    全量生成 STRM 的预览与写入都是 ``strm_generate``；重建元数据与强制重刮
    都是 ``metadata_scrape``。页面上要能分别回答「上一次真的写盘是什么时候」，
    所以回查得带上 mode。
    """
    connection = database(tmp_path)
    store = JobStore(connection)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
    read = JobReadModel(connection, store)

    preview = center.enqueue_strm_generate("manual", mode="preview")
    store.finish(preview["jobId"], "succeeded", "预览完成")

    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["strm.generate.preview"]["lastRun"]["jobId"] == preview["jobId"]
    assert by_id["strm.generate.preview"]["lastRun"]["state"] == "succeeded"
    # 写入从来没跑过，不能被预览那次顶上。
    assert by_id["strm.generate.apply"]["lastRun"] is None

    temp = center.enqueue_temp_organize("manual", preview=True)
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["temp.organize"]["active"] is None
    assert by_id["temp.organize.preview"]["active"]["jobId"] == temp["jobId"]
    store.finish(temp["jobId"], "succeeded", "预演完成")
    assert next(item for item in read.operations() if item["id"] == "temp.organize")["lastRun"] is None

    sweep = center.enqueue_metadata_scrape(force=False, source="manual")
    store.finish(sweep["jobId"], "failed", "刮削失败")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["metadata.rebuild"]["lastRun"]["state"] == "failed"
    assert by_id["metadata.force"]["lastRun"] is None


def test_operation_last_run_ignores_per_title_scrapes(tmp_path):
    """按标题排的刮削不是「全库重建元数据」跑过一次。

    ``metadata_scrape`` 每入库一部剧就排一条，只有 target_id='all' 的那条
    才是维护页上的那个动作。不看 target_id 的话，这一行永远显示「刚跑过」。
    """
    connection = database(tmp_path)
    store = JobStore(connection)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
    read = JobReadModel(connection, store)

    single = center.enqueue_metadata_scrape(
        tmdb_id=271016, kind="tv", media_dir="/Media/剧集/九门", source="pipeline",
    )
    store.finish(single["jobId"], "succeeded", "单部刮削完成")

    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["metadata.rebuild"]["lastRun"] is None
    assert by_id["metadata.force"]["lastRun"] is None


def test_operation_reports_the_run_that_is_still_going(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
    read = JobReadModel(connection, store)

    job = center.enqueue_strm_rebuild("manual")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["strm.rebuild"]["active"]["jobId"] == job["jobId"]
    assert by_id["strm.rebuild"]["lastRun"] is None

    store.finish(job["jobId"], "succeeded", "重建完成")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["strm.rebuild"]["active"] is None
    assert by_id["strm.rebuild"]["lastRun"]["jobId"] == job["jobId"]

    # 取消也是「人动过它」，页面上要看得见。
    second = center.enqueue_strm_rebuild("manual")
    store.finish(second["jobId"], "cancelled", "已取消")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["strm.rebuild"]["lastRun"]["jobId"] == second["jobId"]
    assert by_id["strm.rebuild"]["lastRun"]["state"] == "cancelled"


def test_scheduled_and_manual_runs_of_one_operation_share_a_row(tmp_path):
    """定时那条和手动那条是同一个动作，不能各记各的。"""
    connection = database(tmp_path)
    store = JobStore(connection)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
    read = JobReadModel(connection, store)

    scheduled = center.enqueue_automation("subscription.reconcile", "scheduled")
    store.finish(scheduled["jobId"], "succeeded", "同步完成")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["subscription.reconcile"]["lastRun"]["source"] == "scheduled"

    manual = center.enqueue_operation("subscription.reconcile", "manual")
    store.finish(manual["jobId"], "succeeded", "同步完成")
    by_id = {item["id"]: item for item in read.operations()}
    assert by_id["subscription.reconcile"]["lastRun"]["source"] == "manual"
    assert by_id["subscription.reconcile"]["schedulable"] is True
    assert by_id["subscription.reconcile"]["cron"]
    assert by_id["strm.rebuild"]["schedulable"] is False
    assert by_id["strm.rebuild"]["cron"] is None


def test_unknown_operation_is_rejected_before_anything_is_queued(tmp_path):
    connection = database(tmp_path)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace()), SimpleNamespace())
    with pytest.raises(KeyError):
        center.enqueue_operation("strm.generate.takeover", "manual")
    assert connection.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0


def test_first_prune_runs_on_a_freshly_booted_machine(tmp_path, monkeypatch):
    """开机后头五分钟也要清理，而 CI 的机器永远处在头五分钟里。

    time.monotonic() 数的是开机以来的秒数，不是纪元时间。拿 0.0 当
    「还没清理过」的哨兵，在一台刚起来的机器上就等于说「刚清理过」，
    第一次清理被跳过。本地跑不出来——笔记本的开机时长以天计，这个减法
    永远够大。CI runner 是新起的虚拟机，`assert [] == [30]` 就是它。
    """
    connection = database(tmp_path)
    center = _cleanup_center(connection, None)
    calls = []
    center.store = SimpleNamespace(prune=lambda days: calls.append(days))
    # 开机 12 秒：一台刚拉起来的 runner。
    monkeypatch.setattr(time, "monotonic", lambda: 12.0)

    center._prune_if_due()
    assert calls == [30]
    # 节流本身仍然成立：紧接着的第二次不跑。
    center._prune_if_due()
    assert calls == [30]


def _scanned_pack(tmp_path):
    """一次读完的扫描：85 集对上了文件，86 集没有。"""

    connection = database(tmp_path)
    center, _ = _cherry_pick_center(connection, {
        "files": [
            {"fileId": "f85", "name": "吞噬星空 第85集.mp4", "size": 900,
             "parents": ["吞噬星空 4K"]},
        ],
        "directoriesVisited": 2,
        "truncated": None,
    })
    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    asyncio.run(center._execute(center.store.acquire_for_lane("resources")))
    center.store.finish(job["jobId"], "succeeded", "作业执行完成")
    return connection, center, job


def test_a_scan_stops_offering_the_episodes_that_left_waiting(tmp_path):
    connection, center, job = _scanned_pack(tmp_path)
    read_model = JobReadModel(connection, center.store, manual_pack_gaps=lambda identifier: center.pipeline.manual_pack_gaps(identifier))
    assert len(read_model.pack_scan(job["jobId"], "sub-pack")["preview"]["rows"]) == 2

    # 85 被转存走了，缺口只剩 86。照片没变，缺口变了——听缺口的。
    remaining = [gap for gap in center.pipeline.manual_pack_gaps("sub-pack") if gap["episode"] == 86]
    center.pipeline.manual_pack_gaps = lambda subscription_id: remaining
    preview = read_model.pack_scan(job["jobId"], "sub-pack")["preview"]
    assert [row["taskId"] for row in preview["rows"]] == [remaining[0]["taskId"]]
    # 计数跟着剩下的行走，不然表格说一套、表头说另一套。
    assert (preview["wantedCount"], preview["matchedCount"]) == (1, 0)
    connection.close()


def test_a_half_picked_scan_is_still_resumable_and_a_finished_one_is_not(tmp_path):
    connection, center, job = _scanned_pack(tmp_path)
    read_model = JobReadModel(connection, center.store, manual_pack_gaps=lambda identifier: center.pipeline.manual_pack_gaps(identifier))

    resumable = read_model.resumable_pack_scan("sub-pack")
    assert resumable["jobId"] == job["jobId"]
    assert resumable["state"] == "succeeded"
    # 两行里只有 85 有文件可挑，86 是空手的，接回去也挑不了它。
    assert resumable["remainingCount"] == 1
    # 展示用的地址不带访问码。
    assert resumable["url"] == "https://115.com/s/pack"

    center.pipeline.manual_pack_gaps = lambda subscription_id: []
    assert read_model.resumable_pack_scan("sub-pack") is None
    connection.close()


def test_a_scan_still_reading_is_the_one_most_worth_getting_back_to(tmp_path):
    connection = database(tmp_path)
    center, _ = _cherry_pick_center(connection, {
        "files": [], "directoriesVisited": 0, "truncated": None,
    })
    job = center.enqueue_share_scan("sub-pack", "https://115.com/s/pack?password=1234")
    read_model = JobReadModel(connection, center.store, manual_pack_gaps=lambda identifier: center.pipeline.manual_pack_gaps(identifier))

    # 还没有表格可数，但 115 的时间已经花出去了，这一个最不能丢。
    resumable = read_model.resumable_pack_scan("sub-pack")
    assert (resumable["jobId"], resumable["state"]) == (job["jobId"], "queued")
    assert resumable["remainingCount"] == 0

    center.store.finish(job["jobId"], "failed", "读不出来", failure_code="share_invalid")
    assert read_model.resumable_pack_scan("sub-pack") is None
    connection.close()


def test_the_newest_usable_scan_wins_over_an_older_one(tmp_path):
    connection, center, first = _scanned_pack(tmp_path)
    read_model = JobReadModel(connection, center.store, manual_pack_gaps=lambda identifier: center.pipeline.manual_pack_gaps(identifier))
    second = center.enqueue_share_scan("sub-pack", "https://115.com/s/later?password=9")
    center.store.finish(second["jobId"], "cancelled", "取消了")

    # 最近的那次被取消了，接着往下找上一次——它还剩得下东西。
    assert read_model.resumable_pack_scan("sub-pack")["jobId"] == first["jobId"]
    connection.close()


def test_running_poll_and_actual_backoff_stay_consistent_in_list_and_detail(tmp_path):
    """A normal next poll is not a backoff, even when the worker releases the lease."""
    connection = database(tmp_path)
    subscription = {
        "id": "retry-label-sub", "title": "标签测试剧", "tmdb_id": 91002,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    store = configured_store(connection)
    read = JobReadModel(connection, JobStore(connection), tasks=store)
    later = iso(utcnow() + timedelta(seconds=120))
    lease_until = iso(utcnow() + timedelta(seconds=60))

    def assert_projection(episode, expected, **fields):
        task, _ = store.create_task(subscription, 1, episode)
        store.set_fields(task["id"], **fields)
        identifier = f"media:{task['id']}"
        assert read.detail(identifier)["state"] == expected
        items = read.list(module="media", state=expected)["items"]
        assert next(item for item in items if item["id"] == identifier)["state"] == expected
        if expected != "waiting_retry":
            retries = read.list(module="media", state="waiting_retry")["items"]
            assert identifier not in {item["id"] for item in retries}

    for index, state in enumerate((
        "searching", "transferring", "organizing", "generating_strm", "awaiting_delivery",
    )):
        assert_projection(10 + index, "running", state=state, next_run_at=later)

    # Pending with a backoff but no active lease still needs a later retry.
    assert_projection(20, "waiting_retry", state="pending_transfer", next_run_at=later)
    assert_projection(21, "running", state="pending_organize", next_run_at=later, lease_until=lease_until)
    assert_projection(22, "succeeded", state="completed", next_run_at=later)
    assert_projection(23, "failed", state="failed", next_run_at=later)
    connection.close()


def _alias_pipeline(connection, **fields):
    """探测作业跑完会重新分类、唤醒等资源的任务——假 pipeline 得接得住这两下。"""

    return SimpleNamespace(
        store=configured_store(connection), config=AppConfig(),
        refresh_awaiting_selection_candidates=lambda subscription, **_: 0,
        **fields,
    )


def test_the_season_alias_probe_lets_the_dates_pick_the_offset(tmp_path):
    """发布组的「第 3 季」是 TMDB 的第 107 集起——候选来自剧集组，判据是日期。

    判得死就当场生效：``applied_at`` 跟着写上，资源库的覆盖当轮就跟着重算。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-alias-probe", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    resources = ResourceCatalog(connection)
    air = {
        number: (datetime(2024, 9, 10) + timedelta(days=7 * (number - 107))).date().isoformat()
        for number in range(1, 201)
    }
    for episode, published in ((16, air[122]), (49, air[155]), (59, air[165])):
        resources.ingest(
            "pansou", f"一念永恒 S03E{episode:02d}",
            f"https://115cdn.com/s/eternal-{episode}",
            source_key=f"pansou:eternal-{episode}", published_at=f"{published}T10:00:00",
        )

    tmdb = SimpleNamespace(
        media_details=AsyncMock(return_value={"seasons": [{"season": 1, "episodeCount": 200}]}),
        episode_groups=AsyncMock(return_value=[
            {"id": "grp-1", "name": "分季（Seasons）", "type": 6,
             "groupCount": 4, "episodeCount": 200},
            # 空组要被跳过：沧元图有两组集数为 0。
            {"id": "grp-empty", "name": "人物篇", "type": 2,
             "groupCount": 0, "episodeCount": 0},
        ]),
        episode_group=AsyncMock(return_value=[
            {"order": order, "name": name, "episodes": [
                {"season": 1, "episode": number} for number in range(start, stop)
            ]}
            for order, name, start, stop in (
                (1, "磨砺篇", 1, 53), (2, "传承篇", 53, 107),
                (3, "质子篇", 107, 166), (4, "最终篇", 166, 201),
            )
        ]),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": number, "air_date": air[number], "aired": True}
            for number in range(1, 201)
        ]),
        # 搜不到同族条目：这部剧的候选只能来自它自己的剧集组。
        search_tv=AsyncMock(return_value=[]),
    )
    pipeline = _alias_pipeline(connection, subscription_repo=repo, resources=resources, tmdb=tmdb)
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    aliases = SeasonAliasStore(connection).list_for(107371)
    assert [(row["publisher_episode_from"], row["episode_span"]) for row in aliases] == [(16, 1), (49, 1), (59, 1)]
    assert aliases[0]["publisher_season"] == 3
    assert aliases[0]["episode_offset"] == 106
    assert aliases[0]["episode_span"] == 1
    assert aliases[0]["state"] == "active"
    # 判得死就当场生效：``decide`` 说的「没有第二个说得通的方案」就是「不用再问人」。
    assert aliases[0]["applied_at"] is not None
    assert aliases[0]["applied_by"] == "auto"
    assert SeasonAliasStore(connection).applied_map(107371)[3][0]["episode_offset"] == 106
    assert center.store.get(job["jobId"])["state"] == "succeeded"
    assert "season_alias_probe" in LANE_KINDS["resources"]


def test_mapping_from_a_named_sibling_skips_the_three_judgements(tmp_path):
    """人指着一个 TMDB 条目说「按它来」，就不必再在几个候选之间挑了。

    对撞本身不需要资源证据——同一天播出的两集就是同一集，那是 TMDB 自己的两份
    记录在互相印证。``score_candidates`` 仍跑一次，但只当摆出来的佐证。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-map-sibling", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    air = {
        number: (datetime(2020, 8, 12) + timedelta(days=7 * (number - 1))).date().isoformat()
        for number in range(1, 201)
    }
    SiblingStore(connection).upsert_many(107371, [{
        "sibling_tmdb_id": 331477, "title": "一念永恒", "marker": "",
        "state": "duplicate",
    }])
    # 同族条目把这 200 集切成四季：52 + 54 + 59 + 35。
    shape = [(1, 1, 52), (2, 53, 54), (3, 107, 59), (4, 166, 35)]

    async def season_episodes(tmdb_id, season):
        if int(tmdb_id) == 107371:
            return [
                {"season": 1, "episode": number, "air_date": air[number], "aired": True}
                for number in range(1, 201)
            ]
        first, count = next((f, c) for s, f, c in shape if s == season)
        return [
            {"season": season, "episode": number,
             "air_date": air[first + number - 1], "aired": True}
            for number in range(1, count + 1)
        ]

    async def media_details(media_kind, tmdb_id):
        if int(tmdb_id) == 107371:
            return {"seasons": [{"season": 1, "episodeCount": 200}]}
        return {"seasons": [
            {"season": season, "episodeCount": count} for season, _, count in shape
        ]}

    tmdb = SimpleNamespace(
        media_details=AsyncMock(side_effect=media_details),
        season_episodes=AsyncMock(side_effect=season_episodes),
    )
    pipeline = _alias_pipeline(
        connection, subscription_repo=repo, resources=ResourceCatalog(connection), tmdb=tmdb,
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(
        subscription["id"], "manual", sibling_tmdb_id=331477,
    )
    # 换了 mode，才不会和正在跑的「重新探测」互相顶掉。
    assert center.store.get(job["jobId"])["mode"] == "tmdb_sibling:331477"
    assert "《一念永恒》" in center.store.get(job["jobId"])["title"]
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    aliases = SeasonAliasStore(connection).list_for(107371)
    # 第 1 季在两边一模一样（偏移 0、同一个季号），记下来只是添一行永远不生效的
    # 东西，所以跳过。
    assert [row["publisher_season"] for row in aliases] == [2, 3, 4]
    assert [row["episode_offset"] for row in aliases] == [52, 106, 165]
    assert {row["source"] for row in aliases} == {"tmdb_sibling"}
    assert {row["source_tmdb_id"] for row in aliases} == {331477}
    # 你点这个按钮说的就是「按它的编号来」，算完当场生效，不再问第二遍。
    assert all(row["applied_at"] is not None for row in aliases)
    assert all(row["applied_by"] == "user" for row in aliases)
    assert all(row["state"] == "active" for row in aliases)
    assert center.store.get(job["jobId"])["state"] == "succeeded"


def test_mapping_from_a_sibling_leaves_what_a_person_already_settled(tmp_path):
    """人按别的出处应用过或否决过的季号，点这个条目的映射也推不翻。"""

    connection = database(tmp_path)
    subscription = {
        "id": "sub-map-settled", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    aliases = SeasonAliasStore(connection)
    aliases.record(107371, 2, {
        "candidate": AliasCandidate.plain(1, 999, 54, "人自己定的"),
        "state": "active", "reason": "人定的", "matches": [], "alternatives": [],
    }, applied_by="user")
    air = {
        number: (datetime(2020, 8, 12) + timedelta(days=7 * (number - 1))).date().isoformat()
        for number in range(1, 201)
    }
    SiblingStore(connection).upsert_many(107371, [{
        "sibling_tmdb_id": 331477, "title": "一念永恒", "marker": "",
        "state": "duplicate",
    }])
    shape = [(1, 1, 52), (2, 53, 54)]

    async def season_episodes(tmdb_id, season):
        if int(tmdb_id) == 107371:
            return [
                {"season": 1, "episode": number, "air_date": air[number], "aired": True}
                for number in range(1, 108)
            ]
        first, count = next((f, c) for s, f, c in shape if s == season)
        return [
            {"season": season, "episode": number,
             "air_date": air[first + number - 1], "aired": True}
            for number in range(1, count + 1)
        ]

    async def media_details(media_kind, tmdb_id):
        if int(tmdb_id) == 107371:
            return {"seasons": [{"season": 1, "episodeCount": 107}]}
        return {"seasons": [
            {"season": season, "episodeCount": count} for season, _, count in shape
        ]}

    tmdb = SimpleNamespace(
        media_details=AsyncMock(side_effect=media_details),
        season_episodes=AsyncMock(side_effect=season_episodes),
    )
    pipeline = _alias_pipeline(
        connection, subscription_repo=repo, resources=ResourceCatalog(connection), tmdb=tmdb,
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(
        subscription["id"], "manual", sibling_tmdb_id=331477,
    )
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    rows = aliases.list_for(107371)
    assert [row["publisher_season"] for row in rows] == [2]
    assert rows[0]["episode_offset"] == 999, "人定的那条一个字都不能动"
    assert center.store.get(job["jobId"])["state"] == "succeeded"
    detail = center.store.events(job["jobId"])[-1]["detail"]
    assert "你在别的条目上处理过" in detail


def test_mapping_from_a_sibling_takes_over_what_the_machine_or_this_entry_left(tmp_path):
    """生产上的死路：《一念永恒》S03 先被剧集组自动判给了本订阅，第二天人按 331477
    映射，S03 被当成「你已处理过」跳掉，从此改不回来。

    机器判的季号、这个条目自己被否决过的季号，都是这一次点击要推翻的。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-map-takeover", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    aliases = SeasonAliasStore(connection)
    aliases.record(107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    })
    aliases.record(107371, 4, {
        "candidate": AliasCandidate.plain(1, 999, 30, "同族条目《一念永恒》", 331477),
        "state": "active", "reason": "人定的", "matches": [], "alternatives": [],
    }, applied_by="user")
    aliases.reject(107371, 4)
    air = {
        number: (datetime(2020, 8, 12) + timedelta(days=7 * (number - 1))).date().isoformat()
        for number in range(1, 201)
    }
    SiblingStore(connection).upsert_many(107371, [{
        "sibling_tmdb_id": 331477, "title": "一念永恒", "marker": "",
        "state": "duplicate",
    }])
    shape = [(1, 1, 52), (2, 53, 54), (3, 107, 59), (4, 166, 30)]

    async def season_episodes(tmdb_id, season):
        if int(tmdb_id) == 107371:
            return [
                {"season": 1, "episode": number, "air_date": air[number], "aired": True}
                for number in range(1, 196)
            ]
        first, count = next((f, c) for s, f, c in shape if s == season)
        return [
            {"season": season, "episode": number,
             "air_date": air[first + number - 1], "aired": True}
            for number in range(1, count + 1)
        ]

    async def media_details(media_kind, tmdb_id):
        if int(tmdb_id) == 107371:
            return {"seasons": [{"season": 1, "episodeCount": 195}]}
        return {"seasons": [
            {"season": season, "episodeCount": count} for season, _, count in shape
        ]}

    tmdb = SimpleNamespace(
        media_details=AsyncMock(side_effect=media_details),
        season_episodes=AsyncMock(side_effect=season_episodes),
    )
    pipeline = _alias_pipeline(
        connection, subscription_repo=repo, resources=ResourceCatalog(connection), tmdb=tmdb,
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(
        subscription["id"], "manual", sibling_tmdb_id=331477,
    )
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    rows = {row["publisher_season"]: row for row in aliases.list_for(107371)}
    assert sorted(rows) == [2, 3, 4]
    assert {
        season: (row["source_tmdb_id"], row["applied_by"], row["state"])
        for season, row in rows.items()
    } == {
        2: (331477, "user", "active"),
        # 旧自动记录没有来源证据，不能阻止本次人工确认。
        3: (331477, "user", "active"),
        # 这个条目自己被否决过的季号，这一次点击推得翻。
        4: (331477, "user", "active"),
    }
    assert alias_same_as(rows[3]) == []
    assert (rows[3]["episode_offset"], rows[3]["episode_span"]) == (106, 59)
    assert (rows[4]["episode_offset"], rows[4]["episode_span"]) == (165, 30)
    detail = center.store.events(job["jobId"])[-1]["detail"]
    assert "3 个季号的映射已生效" in detail
    assert "未覆盖" not in detail


def test_the_only_episode_group_is_this_subscriptions_second_numbering(tmp_path):
    """人明确选择的剧集组可以作为第二套编号，自动判断不据唯一性推断。

    人早先按 331477 映射过的 S02/S04 和剧集组落点一模一样——重新探测后记在本订阅
    名下，331477 记进 sameAs；人把剧集组关掉，它们还给 331477。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-alias-group", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    resources = ResourceCatalog(connection)
    air = {
        number: (datetime(2024, 9, 10) + timedelta(days=7 * (number - 107))).date().isoformat()
        for number in range(1, 201)
    }
    for season, episode, tmdb_episode in ((2, 10, 62), (3, 16, 122), (4, 5, 170)):
        resources.ingest(
            "pansou", f"一念永恒 S{season:02d}E{episode:02d}",
            f"https://115cdn.com/s/group-{season}",
            source_key=f"pansou:group-{season}",
            published_at=f"{air[tmdb_episode]}T10:00:00",
        )
    aliases = SeasonAliasStore(connection)
    base = {"state": "active", "reason": "人定的", "matches": [], "alternatives": []}
    aliases.record(107371, 2, {
        **base, "candidate": AliasCandidate.plain(1, 52, 54, "同族条目", 331477),
    }, applied_by="user")
    # 第一版探测留下的那条：出处为空、label 不带组名。
    aliases.record(107371, 3, {
        **base, "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
    })
    aliases.record(107371, 4, {
        **base, "candidate": AliasCandidate.plain(1, 165, 35, "同族条目", 331477),
    }, applied_by="user")

    tmdb = SimpleNamespace(
        media_details=AsyncMock(return_value={"seasons": [{"season": 1, "episodeCount": 200}]}),
        episode_groups=AsyncMock(return_value=[
            {"id": "grp-1", "name": "分季（Seasons）", "type": 6,
             "groupCount": 4, "episodeCount": 200},
        ]),
        episode_group=AsyncMock(return_value=[
            {"order": order, "name": name, "episodes": [
                {"season": 1, "episode": number} for number in range(start, stop)
            ]}
            for order, name, start, stop in (
                (1, "磨砺篇", 1, 53), (2, "传承篇", 53, 107),
                (3, "质子篇", 107, 166), (4, "最终篇", 166, 201),
            )
        ]),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": number, "air_date": air[number], "aired": True}
            for number in range(1, 201)
        ]),
        search_tv=AsyncMock(return_value=[]),
    )
    pipeline = _alias_pipeline(connection, subscription_repo=repo, resources=resources, tmdb=tmdb)
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())

    AliasRuleStore(connection).choose(107371, "grp-1", "user", "你选了这个剧集组")
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))
    rows = {row["publisher_season"]: row for row in aliases.list_for(107371)}
    assert {
        season: (row["source"], row["source_tmdb_id"], row["episode_offset"], alias_same_as(row))
        for season, row in rows.items()
    } == {
        2: ("tmdb_group", None, 52, [331477]),
        3: ("tmdb_group", None, 106, []),
        4: ("tmdb_group", None, 165, [331477]),
    }
    assert "分季（Seasons）" in rows[3]["evidence_json"]
    rule = AliasRuleStore(connection).get(107371)
    assert (rule["group_id"], rule["chosen_by"], rule["reason"]) == (
        "grp-1", "user", "你选了这个剧集组",
    )
    detail = center.store.events(job["jobId"])[-1]["detail"]
    assert "按剧集组「分季（Seasons）」翻译了 3 个季号" in detail

    # 人把剧集组关掉：S02/S04 还给 331477，S03 撤下交给后备——一份资源判不死。
    AliasRuleStore(connection).choose(107371, None, "user", "你选了不用剧集组")
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))
    rows = {row["publisher_season"]: row for row in aliases.list_for(107371)}
    assert {
        season: (row["source_tmdb_id"], row["applied_by"])
        for season, row in rows.items() if season != 3
    } == {2: (331477, "user"), 4: (331477, "user")}
    assert 3 not in aliases.applied_map(107371)
    detail = center.store.events(job["jobId"])[-1]["detail"]
    assert "没用剧集组：你选了不用剧集组" in detail


def test_a_manual_probe_is_not_swallowed_by_a_pending_automatic_one(tmp_path):
    """人点「重新探测」「换剧集组」时，同一部剧可能正排着一次自动探测。

    并进去就按自动模式跑：旧组的别名不撤、已定的季号不重判。人点的单独排；选择
    没变连点几下还是那一个；换了组另排——正在跑的那次可能已经读过旧选择。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-alias-dedupe", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    pipeline = _alias_pipeline(
        connection, subscription_repo=repo, resources=ResourceCatalog(connection),
        tmdb=SimpleNamespace(),
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    rules = AliasRuleStore(connection)

    auto = center.enqueue_season_alias_probe(subscription["id"], "auto")
    manual = center.enqueue_season_alias_probe(subscription["id"], "manual")
    assert (manual["jobId"] != auto["jobId"], manual["deduplicated"]) == (True, False)
    assert center.store.get(manual["jobId"])["source"] == "manual"
    assert center.enqueue_season_alias_probe(subscription["id"], "manual")["jobId"] == manual["jobId"]
    assert center.enqueue_season_alias_probe(subscription["id"], "auto")["jobId"] == auto["jobId"]

    seen = {auto["jobId"], manual["jobId"]}
    for group_id, reason in (("grp-1", "你选的剧集组"), (None, "你选了不用剧集组")):
        rules.choose(107371, group_id, "user", reason)
        chosen = center.enqueue_season_alias_probe(subscription["id"], "manual")
        assert chosen["jobId"] not in seen
        assert center.enqueue_season_alias_probe(subscription["id"], "manual")["jobId"] == chosen["jobId"]
        seen.add(chosen["jobId"])


def test_new_evidence_automatically_reopens_old_machine_mapping(tmp_path):
    """自动结论随来源和日期证据刷新；人工重探同一证据保持幂等。"""

    connection = database(tmp_path)
    subscription = {
        "id": "sub-alias-rejudge", "title": "一念永恒", "tmdb_id": 107371,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    resources = ResourceCatalog(connection)
    air = {
        number: (datetime(2024, 9, 10) + timedelta(days=7 * (number - 107))).date().isoformat()
        for number in range(1, 201)
    }
    for episode, published in ((16, air[122]), (49, air[155]), (59, air[165])):
        resources.ingest(
            "pansou", f"一念永恒 S03E{episode:02d}",
            f"https://115cdn.com/s/rejudge-{episode}",
            source_key=f"pansou:rejudge-{episode}", published_at=f"{published}T10:00:00",
        )
    aliases = SeasonAliasStore(connection)
    # 上一轮判错了：季标签当成了装饰，S03E49 被翻成 S01E49。
    aliases.record(107371, 3, {
        "candidate": AliasCandidate.plain(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号"),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    })

    tmdb = SimpleNamespace(
        media_details=AsyncMock(return_value={"seasons": [{"season": 1, "episodeCount": 200}]}),
        episode_groups=AsyncMock(return_value=[
            {"id": "grp-1", "name": "分季（Seasons）", "type": 6,
             "groupCount": 4, "episodeCount": 200},
        ]),
        episode_group=AsyncMock(return_value=[
            {"order": order, "name": name, "episodes": [
                {"season": 1, "episode": number} for number in range(start, stop)
            ]}
            for order, name, start, stop in (
                (1, "磨砺篇", 1, 53), (2, "传承篇", 53, 107),
                (3, "质子篇", 107, 166), (4, "最终篇", 166, 201),
            )
        ]),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": number, "air_date": air[number], "aired": True}
            for number in range(1, 201)
        ]),
        search_tv=AsyncMock(return_value=[]),
    )
    pipeline = _alias_pipeline(connection, subscription_repo=repo, resources=resources, tmdb=tmdb)
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())

    job = center.enqueue_season_alias_probe(subscription["id"], "auto")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))
    assert aliases.applied_map(107371)[3][0]["episode_offset"] == 106

    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))
    rows = aliases.list_for(107371)
    assert [(row["publisher_episode_from"], row["episode_offset"], row["episode_span"]) for row in rows] == [(16, 106, 1), (49, 106, 1), (59, 106, 1)]
    assert (rows[0]["state"], rows[0]["applied_by"]) == ("active", "auto")


def test_the_season_alias_probe_also_fires_when_the_episode_number_overshoots(tmp_path):
    """发布组写着 S01E18，而 TMDB 第 1 季只有 15 集——集号才是那个特征。

    季号写的就是 1，「季号超出季数」这一条根本不占。触发靠的是集号越界，
    判出来的对照跨了两季：第 1–15 集在 TMDB 第 1 季，第 16 集起在第 2 季。
    """

    connection = database(tmp_path)
    subscription = {
        "id": "sub-absolute-probe", "title": "斩神之凡尘神域", "tmdb_id": 259231,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    repo = SubscriptionRepo(connection)
    repo.add(subscription)
    resources = ResourceCatalog(connection)
    air = {}
    for season, count, base in ((1, 15, 0), (2, 15, 15)):
        for number in range(1, count + 1):
            air[(season, number)] = (
                datetime(2025, 1, 1) + timedelta(days=7 * (base + number - 1))
            ).date().isoformat()
    for episode, aired in ((18, air[(2, 3)]), (22, air[(2, 7)])):
        resources.ingest(
            "pansou", f"斩神之凡尘神域 S01E{episode}",
            f"https://115cdn.com/s/zhanshen-{episode}",
            source_key=f"pansou:zhanshen-{episode}", published_at=f"{aired}T10:00:00",
        )

    async def season_episodes(tmdb_id, season):
        return [
            {"season": season, "episode": number, "air_date": air[(season, number)],
             "aired": True}
            for number in range(1, 16)
        ]

    tmdb = SimpleNamespace(
        media_details=AsyncMock(return_value={"seasons": [
            {"season": 1, "episodeCount": 15}, {"season": 2, "episodeCount": 15},
        ]}),
        # 这部剧 TMDB 上没有剧集组，候选只能来自各季长度。
        episode_groups=AsyncMock(return_value=[]),
        episode_group=AsyncMock(return_value=[]),
        season_episodes=season_episodes,
        search_tv=AsyncMock(return_value=[]),
    )
    pipeline = _alias_pipeline(connection, subscription_repo=repo, resources=resources, tmdb=tmdb)
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    aliases = SeasonAliasStore(connection).list_for(259231)
    assert [
        (row["publisher_season"], row["publisher_episode_from"], row["tmdb_season"],
         row["episode_offset"], row["episode_span"], row["state"])
        for row in aliases
    ] == [(1, 18, 2, -15, 1, "active"), (1, 22, 2, -15, 1, "active")]
    # 生效是整季一起的：半截生效等于把覆盖写成一半。
    assert all(row["applied_at"] is not None for row in aliases)
    assert len(SeasonAliasStore(connection).applied_map(259231)[1]) == 2
    assert center.store.get(job["jobId"])["state"] == "succeeded"


def _zhanshen_tmdb(air, sibling_air):
    """本号只有一季 27 集且没有剧集组；兄弟《斩神 第2季》是 S01E16 起的那 12 集。"""

    async def media_details(media_type, tmdb_id):
        if int(tmdb_id) == 326935:
            return {"seasons": [{"season": 1, "episodeCount": 12}]}
        return {"seasons": [{"season": 1, "episodeCount": 27}]}

    async def season_episodes(tmdb_id, season):
        table = sibling_air if int(tmdb_id) == 326935 else air
        return [
            {"season": 1, "episode": number, "air_date": date, "aired": True}
            for number, date in sorted(table.items())
        ]

    return SimpleNamespace(
        media_details=media_details,
        episode_groups=AsyncMock(return_value=[]),
        episode_group=AsyncMock(return_value=[]),
        season_episodes=season_episodes,
        search_tv=AsyncMock(return_value=[TMDBCandidate(
            id=326935, title="斩神 第2季", original_title="Zhan Shen 2",
            year=2026, poster_path=None, origin_country=["CN"],
            original_language="zh", first_air_date="2026-04-19",
        )]),
    )


def _zhanshen_subscription(connection, publisher_episodes, air):
    subscription = {
        "id": "sub-sibling", "title": "斩神之凡尘神域", "tmdb_id": 259231,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    resources = ResourceCatalog(connection)
    for episode in publisher_episodes:
        resources.ingest(
            "pansou", f"斩神之凡尘神域 S02E{episode:02d}",
            f"https://115cdn.com/s/zhanshen-sib-{episode}",
            source_key=f"pansou:zhanshen-sib-{episode}",
            published_at=f"{air[15 + episode]}T10:00:00",
        )
    return subscription, resources


def test_a_sibling_tmdb_entry_supplies_the_offset_the_episode_groups_could_not(tmp_path):
    """本号没有剧集组，偏移只能从同族条目《斩神 第2季》的播出日期里来。

    落点仍然记在本号的坐标下——兄弟号只当翻译词典，``source_tmdb_id`` 记的是
    这条对照凭谁算出来的。
    """

    connection = database(tmp_path)
    air = {
        number: (datetime(2026, 1, 4) + timedelta(days=7 * (number - 1))).date().isoformat()
        for number in range(1, 28)
    }
    sibling_air = {number: air[15 + number] for number in range(1, 13)}
    subscription, resources = _zhanshen_subscription(connection, (3, 7), air)
    pipeline = _alias_pipeline(
        connection, subscription_repo=SubscriptionRepo(connection), resources=resources,
        tmdb=_zhanshen_tmdb(air, sibling_air),
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    aliases = SeasonAliasStore(connection).list_for(259231)
    assert [
        (row["publisher_season"], row["tmdb_season"], row["episode_offset"],
         row["publisher_episode_from"], row["episode_span"], row["state"], row["source"], row["source_tmdb_id"])
        for row in aliases
    ] == [(2, 1, 15, 3, 1, "active", "tmdb_sibling", 326935), (2, 1, 15, 7, 1, "active", "tmdb_sibling", 326935)]
    # 自动挑中的同族候选也是机器判的，记 ``auto``——人指的那种才钉死不给覆盖。
    assert all(row["applied_at"] is not None for row in aliases)
    assert all(row["applied_by"] == "auto" for row in aliases)
    assert "《斩神 第2季》(326935)" in json.loads(aliases[0]["evidence_json"])["label"]

    # 名单默认不绑：发现一个兄弟不等于授权它往订阅里塞集号。
    siblings = SiblingStore(connection).list_for(259231)
    assert [(row["sibling_tmdb_id"], row["state"]) for row in siblings] == [
        (326935, "blocked")
    ]


def test_the_probe_builds_the_sibling_list_even_with_no_season_to_translate(tmp_path):
    """季号本来就对得上的剧也要有名单——隔离那一头等着用它。"""

    connection = database(tmp_path)
    air = {
        number: (datetime(2026, 1, 4) + timedelta(days=7 * (number - 1))).date().isoformat()
        for number in range(1, 28)
    }
    subscription = {
        "id": "sub-nosiblingtarget", "title": "斩神之凡尘神域", "tmdb_id": 259231,
        "season": 1, "kind": "tv", "enabled": True, "start_episode": 1,
        "category": "剧集",
    }
    SubscriptionRepo(connection).add(subscription)
    resources = ResourceCatalog(connection)
    resources.ingest(
        "pansou", "斩神之凡尘神域 S01E05", "https://115cdn.com/s/zhanshen-plain",
        source_key="pansou:zhanshen-plain", published_at=f"{air[5]}T10:00:00",
    )
    pipeline = _alias_pipeline(
        connection, subscription_repo=SubscriptionRepo(connection), resources=resources,
        tmdb=_zhanshen_tmdb(air, {}),
    )
    center = JobCenter(connection, pipeline_double(connection, pipeline), SimpleNamespace())
    job = center.enqueue_season_alias_probe(subscription["id"], "manual")
    asyncio.run(center._season_alias_probe(center.store.get(job["jobId"])))

    assert SeasonAliasStore(connection).list_for(259231) == []
    assert [row["sibling_tmdb_id"] for row in SiblingStore(connection).list_for(259231)] == [
        326935
    ]
    assert center.store.get(job["jobId"])["state"] == "succeeded"
    assert "1 个同族条目" in center.store.events(job["jobId"])[-1]["detail"]


@pytest.mark.parametrize(
    "collected, should_classify", [(0, False), (3, True)],
)
def test_a_sync_that_collected_nothing_does_not_pay_for_classification(
    tmp_path, collected, should_classify,
):
    """一条新分享都没收到，就别为它停半秒。

    ``classify_collected_resources`` 是一整段同步代码（``def`` 不是
    ``async def``），生产采样上一次约 490ms，整段按住事件循环——同期
    ``loop.lag`` 的 max 568ms 和它的 max 570ms 是同一件事。而近 7 天
    2629 次增量同步里只有 100 次真收到了新资源，剩下 97% 是拿半秒的停顿
    换一个零。旁边的 telegram_recent_index 一直守着 chunkResourceCount，
    这里守的是同一个口径的 resource_count。
    """
    connection = database(tmp_path)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-quiet', '123456', '测试频道', 'public', 50, 1,
                       'available', ?, ?)""",
            (now, now),
        )
        connection.execute(
            """INSERT INTO telegram_sync_job
               (id, channel_id, mode, state, priority, limit_count,
                next_run_at, created_at, updated_at, completed_at)
               VALUES ('child-quiet', 'channel-quiet', 'incremental',
                       'completed', 50, 500, ?, ?, ?, ?)""",
            (now, now, now, now),
        )
        connection.execute(
            """INSERT INTO telegram_sync_event
               (id, channel_id, kind, status, message_count,
                resource_count, created_at)
               VALUES ('event-quiet', 'channel-quiet', 'incremental',
                       'success', 41, ?, ?)""",
            (collected, now),
        )

    calls = []

    class Pipeline:
        def classify_collected_resources(self):
            calls.append("classified")
            return {"bindings": 7}

    class Telegram:
        def enqueue_sync(self, channel_id, mode):
            return {"id": "child-quiet", "created": False}

    center = JobCenter(connection, pipeline_double(connection, Pipeline()), Telegram())
    job_id = center.enqueue_telegram_sync("123456", "incremental")["jobId"]
    asyncio.run(center._execute(center.store.acquire()))

    assert bool(calls) is should_classify
    # 不管分不分类，进度照旧按扫过的消息数报——守卫挡掉的是分类，不是收尾。
    assert center.store.get(job_id)["progress_current"] == 41
    connection.close()


def test_temp_organize_freezes_root_across_cloud_await_and_rejects_stale_followups(tmp_path):
    connection = database(tmp_path)
    leftover = '/MediaTemp/九门 (2026)/九门.2026.S01E02.第2集.2160p.10bit.mkv'
    media_root, tree, _ = _nine_gates_library(tmp_path, connection, {
        '/MediaTemp': [_cloud('/MediaTemp/九门 (2026)', directory=True)],
        '/MediaTemp/九门 (2026)': [_cloud(leftover, pickcode='new-pc', size=200)],
    }, library_file={'name': '九门.2026.S01E01.第1集.1080p.mp4', 'size': 100})
    drive = _TempDrive(tree)
    center = _cleanup_center(connection, drive, media_root=media_root)
    original_move = drive.move_file_id
    unrelated = tmp_path / 'new-media' / 'untouched.strm'
    unrelated.parent.mkdir()
    unrelated.write_text('other root')

    async def move_then_change_settings(fid, to_cid):
        await original_move(fid, to_cid)
        center.pipeline.config.localMediaRoot = str(unrelated.parent)
        center.pipeline.config.targetDir = '/NewMedia'

    drive.move_file_id = move_then_change_settings
    _run_temp_organize(center)
    assert unrelated.read_text() == 'other root'
    old = media_root / '剧集' / '九门 (2026) {tmdb-271016}' / 'Season 1' / '九门.2026.S01E01.第1集.1080p.strm'
    assert old.exists()
    follow = dict(connection.execute("SELECT * FROM job_run WHERE kind='strm_generate'").fetchone())
    context = _json(follow['metadata_json'])['inventoryContext']
    assert context['config']['localMediaRoot'] == str(media_root)
    assert context['config']['targetDir'] == '/Media'
    assert context['root']['id'] == center.pipeline.config.inventory['rootId']
    assert connection.execute("SELECT owner_id FROM local_mutation_intent WHERE operation='delete' LIMIT 1").fetchone() is None
    with pytest.raises(ValueError, match='绑定已变化|followup_inventory_context_changed'):
        asyncio.run(center._strm_generate(follow))
    connection.close()


def test_temp_organize_never_attempts_local_removal(tmp_path, monkeypatch):
    from app.services.filesystem_catalog.reader import RootReader

    connection = database(tmp_path)
    leftover = '/MediaTemp/九门 (2026)/九门.2026.S01E01.第1集.2160p.10bit.mkv'
    media_root, tree, _ = _nine_gates_library(tmp_path, connection, {
        '/MediaTemp': [_cloud('/MediaTemp/九门 (2026)', directory=True)],
        '/MediaTemp/九门 (2026)': [_cloud(leftover, pickcode='new-pc', size=200)],
    }, library_file={'name': '九门.2026.S01E01.第1集.1080p.mp4', 'size': 100})
    center = _cleanup_center(connection, _TempDrive(tree), media_root=media_root)
    original = RootReader.unlink_unchanged

    def fail_nfo(reader, ref, expected):
        if ref.endswith('.nfo'):
            raise OSError('metadata delete interrupted')
        return original(reader, ref, expected)

    monkeypatch.setattr(RootReader, 'unlink_unchanged', fail_nfo)
    job_id = center.enqueue_temp_organize()['jobId']
    asyncio.run(center._temp_organize(center.store.get(job_id)))
    assert connection.execute("SELECT COUNT(*) FROM local_mutation_intent").fetchone()[0]==0
    assert len(list(media_root.rglob("*.nfo")))==1
    connection.close()


@pytest.mark.parametrize('error_type', ['timeout', 'connection'])
def test_reconcile_network_failure_defers_with_bounded_retry_and_recovers(tmp_path, monkeypatch, error_type):
    import httpx
    connection = database(tmp_path)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace(config=AppConfig())), SimpleNamespace())
    job_id = enqueue(center.store)['job']['id']
    error = httpx.ReadTimeout('temporary') if error_type == 'timeout' else httpx.ConnectError('temporary')

    async def fail(_job):
        center.closed = True
        raise error

    monkeypatch.setattr(center, '_execute', fail)
    asyncio.run(center._worker('system'))
    first = center.store.get(job_id)
    assert first['state'] == 'waiting_retry'
    assert first['failure_code'] == ('provider_timeout' if error_type == 'timeout' else 'provider_unreachable')
    assert 50 < (datetime.fromisoformat(first['next_run_at']) - utcnow()).total_seconds() <= 60
    with connection:
        connection.execute('UPDATE job_run SET next_run_at=? WHERE id=?', (iso(utcnow() - timedelta(seconds=1)), job_id))

    async def succeed(_job):
        center.closed = True

    monkeypatch.setattr(center, '_execute', succeed)
    center.closed = False
    asyncio.run(center._worker('system'))
    assert center.store.get(job_id)['state'] == 'succeeded'
    assert center.store.get(job_id)['attempt_count'] == 2
    connection.close()


def test_network_retry_budget_and_non_reconcile_failures_remain_terminal(tmp_path):
    import httpx
    connection = database(tmp_path)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace(config=AppConfig())), SimpleNamespace())
    job_id = enqueue(center.store)['job']['id']
    with connection:
        connection.execute('UPDATE job_run SET attempt_count=2 WHERE id=?', (job_id,))
    job = center.store.acquire_for_lane('system')
    assert job['attempt_count'] == 3
    assert not center._defer_reconcile_network_error(job, httpx.ReadTimeout('temporary'))
    assert not center._defer_reconcile_network_error({**job, 'attempt_count': 1, 'kind': 'temp_import_apply'}, httpx.ReadTimeout('temporary'))
    assert not center._defer_reconcile_network_error({**job, 'attempt_count': 1}, ValueError('wrong configuration'))
    connection.close()


def test_failed_season_guard_can_select_a_source_without_replaying_transfer(tmp_path):
    from app.application.subscription_queries import task_episode_fields
    connection = database(tmp_path)
    subscription = {'id': 'source-fix', 'title': '换源剧集', 'tmdb_id': 11001, 'season': 1,
                    'kind': 'tv', 'enabled': True, 'start_episode': 1, 'category': '剧集'}
    SubscriptionRepo(connection).add(subscription)
    pipeline = configured_store(connection)
    task, _ = pipeline.create_task(subscription, 1, 3)
    with connection:
        connection.execute("UPDATE pipeline_task SET completion_policy='asset_delivery_v1' WHERE id=?", (task['id'],))
    pipeline.transition(task['id'], TaskState.SEARCHING, 'search', '检索')
    pipeline.transition(task['id'], TaskState.PENDING_TRANSFER, 'search', '已选源')
    pipeline.fail(task['id'], 'transfer', 'season_unknown', '分享中没有目标文件', True, TaskState.PENDING_SEARCH)
    candidate = pipeline.replace_candidates(task['id'], [{'title': '换源剧集 S01E03', 'url': 'https://115.com/s/source-fix'}])[0]
    read = JobReadModel(connection, JobStore(connection), tasks=pipeline)
    assert read.detail('media:' + task['id'])['canSelectCandidate'] is True
    assert task_episode_fields(read, pipeline.get_task(task['id']))['canSelectCandidate'] is True
    for fields in [dict(delivery_hold_reason='delivery_binding_changed'), dict(completion_policy='legacy_emby'),
                   dict(failure_code='file_not_matched'), dict(transfer_job_id='already-received'),
                   dict(cloud_file_id='received-file'), dict(local_strm_path='/media/already.strm')]:
        guarded = {**pipeline.get_task(task['id']), **fields}
        assert read.media.item(guarded)['canSelectCandidate'] is False
        assert task_episode_fields(read, guarded)['canSelectCandidate'] is False
    with connection:
        connection.execute("UPDATE pipeline_task SET failure_code='file_not_matched' WHERE id=?", (task['id'],))
    with pytest.raises(ValueError, match='不能直接换源'):
        pipeline.select_candidate(task['id'], candidate['id'])
    assert pipeline.selected_candidate(task['id']) is None
    with connection:
        connection.execute("UPDATE pipeline_task SET failure_code='season_unknown' WHERE id=?", (task['id'],))
    with pytest.raises(ValueError):
        pipeline.select_candidate(task['id'], candidate['id'])
    assert pipeline.selected_candidate(task['id']) is None
    assert connection.execute('SELECT count(*) FROM transfer_job').fetchone()[0] == 0
    connection.close()


def test_reconcile_cancel_during_network_failure_does_not_queue_retry(tmp_path):
    import httpx
    connection = database(tmp_path)
    center = JobCenter(connection, pipeline_double(connection, SimpleNamespace(config=AppConfig())), SimpleNamespace())
    job_id = enqueue(center.store)['job']['id']
    job = center.store.acquire_for_lane('system')
    with connection:
        connection.execute('UPDATE job_run SET cancel_requested=1 WHERE id=?', (job_id,))
    assert center._defer_reconcile_network_error(job, httpx.ReadTimeout('temporary'))
    assert center.store.get(job_id)['state'] == 'cancelled'
    assert center.store.get(job_id)['next_run_at'] is None
    connection.close()


@pytest.mark.parametrize("code,reason", [
    ("file_not_matched", "original_file"),
    ("file_identity_unconfirmed", "original_file"),
    ("file_target_conflict", "original_file"),
    ("transfer_timeout", "original_transfer"),
])
def test_unresolved_review_survives_history_clear_and_old_dismissal(tmp_path, code, reason):
    from app.job_center.decision_inbox import decision_page

    conn, pipeline, store, read = _notification_fixture(tmp_path)
    sub = SubscriptionRepo(conn).fetch_all()[0]
    task, _ = pipeline.create_task(sub, 1, 42)
    pipeline.set_fields(task["id"], state="failed", failure_code=code, retryable=False)
    before = pipeline.get_task(task["id"])
    key = "media:" + task["id"]
    try:
        assert store.clear_failed()["hiddenMediaTasks"] == 0
        with conn:
            conn.execute("INSERT INTO job_center_media_dismissal VALUES(?,?,?)",
                         (task["id"], before["updated_at"], before["updated_at"]))
        assert read.summary()["clearableFailedCount"] == 0
        assert sum(read.summary()["humanFunctions"].values()) == 1
        for scope in ("all", "resources"):
            page = decision_page(conn, "", scope, 10, None)
            exact = decision_page(conn, "", scope, 1, None, decision_id=key)
            assert page["items"] == exact["items"]
            assert exact["items"][0]["reason"] == reason
            assert exact["items"][0].get("transferReview") == {
                "transfer_timeout": "timeout",
            }.get(code)
        assert pipeline.get_task(task["id"]) == before
        with conn:
            conn.execute("UPDATE subscription SET enabled=0 WHERE id=?", (sub["id"],))
        assert not decision_page(conn, "", "all", 1, None, decision_id=key)["items"]
    finally:
        conn.close()


def test_dismissed_file_review_stays_hidden_only_for_current_inventory(tmp_path):
    from app.job_center.decision_inbox import decision_page

    conn, pipeline, store, read = _notification_fixture(tmp_path)
    sub = SubscriptionRepo(conn).fetch_all()[0]
    task, _ = pipeline.create_task(sub, 1, 42)
    with conn:
        conn.execute("""INSERT INTO asset_root
            (id,path,marker_sha256,device,inode,health,registered_at,updated_at)
            VALUES ('root','/media',?,1,2,'healthy','now','now')""", ("a" * 64,))
        conn.execute("""INSERT INTO asset_scan(id,root_id,binding_version,base_change_seq,status,started_at,lease_until)
            VALUES ('scan','root',1,0,'published','now','now')""")
        conn.execute("UPDATE asset_root SET published_scan_id='scan' WHERE id='root'")
        conn.execute("UPDATE pipeline_task SET state='pending_transfer' WHERE id=?", (task["id"],))
    DeliveryReservationService(conn).reserve(ReservationRequest(
        task_id=task["id"], root_id="root", binding_version=1, drive_id="drive-a",
        media_kind="tv", tmdb_id=sub["tmdb_id"], season=1, episode=42,
        source_sha256=resource_share_hash("https://115cdn.com/s/filled"),
    ))
    pipeline.set_fields(task["id"], state="failed", failure_code="file_identity_unconfirmed", retryable=False)
    with conn:
        conn.execute("""INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id)
            VALUES ('asset','root','e42.strm','scan','scan')""")
        conn.execute("""INSERT INTO asset_version(id,asset_id,fingerprint,observation_json,scan_id,created_at)
            VALUES ('v','asset','fingerprint','{}','scan','now')""")
        conn.execute("UPDATE media_asset SET current_version_id='v' WHERE id='asset'")
        conn.execute("INSERT INTO episode_inventory_asset VALUES('v',1,'scan',?,1,42,?)", (sub["tmdb_id"], "b"*64))
    assert not decision_page(conn, "", "all", 1, None)["items"]
    with conn:
        conn.execute("INSERT INTO job_center_media_dismissal SELECT id,updated_at,updated_at FROM pipeline_task")
    assert not decision_page(conn, "", "all", 1, None)["items"]
    with conn:
        conn.execute("UPDATE media_asset SET state='missing' WHERE id='asset'")
    assert decision_page(conn, "", "all", 1, None)["items"][0]["reason"] == "original_file"
    assert read.summary()["clearableFailedCount"] == 0
    assert store.clear_failed()["hiddenMediaTasks"] == 0
    conn.close()


def test_readonly_prior_acquisitions_never_become_todos_or_per_row_lookups(tmp_path):
    from app.application.subscription_attention import watch_reasons
    from app.application.transfer_recovery import PRIOR_ACQUISITION
    from app.job_center.decision_inbox import decision_page

    conn, pipeline, store, read = _notification_fixture(tmp_path)
    sub = SubscriptionRepo(conn).fetch_all()[0]
    ids = [pipeline.create_task(sub,1,n)[0]["id"] for n in (42,43,67,*range(70,120))]
    choice = pipeline.create_task(sub,1,69)[0]["id"]
    pipeline.set_fields(choice, state="awaiting_selection")
    for key in ids:
        pipeline.set_fields(key,state="failed",failure_code=PRIOR_ACQUISITION,retryable=True)
    changes = conn.total_changes
    for scope in [ids[:1],ids]:
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            assert watch_reasons(conn,scope) == dict.fromkeys(scope,"record")
        finally:
            conn.set_trace_callback(None)
        # One scoped batch for all failed tasks, not one preflight/episode.
        assert len([s for s in statements if s.lstrip().upper().startswith("SELECT")]) <= 2
    key = "media:"+choice
    summary = read.summary()
    assert summary["attentionCount"] == sum(summary["humanFunctions"].values()) == 1
    assert sum(summary["watchFunctions"].values()) == len(ids)
    assert store.clear_failed()["hiddenMediaTasks"] == 0
    # Deliberate manual source choice remains the only task in both inboxes.
    for inbox in ["all","resources"]:
        page = decision_page(conn,"",inbox,1,None)
        assert page["nextCursor"] is None
        assert [r["id"] for r in page["items"]] == [key]
        assert page["items"][0]["reason"] == "source_choice"
    assert {r["id"] for r in read.list(disposition="watch",limit=100)["items"]} == {"media:"+i for i in ids}
    assert [r["id"] for r in read.list(disposition="human")["items"]] == [key]
    assert conn.total_changes == changes
    conn.close()

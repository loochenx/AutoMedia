import sqlite3
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db import Database, SubscriptionRepo
from app.domain import TaskState, resource_share_hash
from app.job_center import JobCenter, JobReadModel, JobStore
from app.pipeline_store import PipelineStore, iso, utcnow
from app.resource_catalog import ResourceCatalog


def database(tmp_path):
    connection = sqlite3.connect(
        tmp_path / "jobs.sqlite", check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    Database.run_migrations(connection)
    return connection


def enqueue(store, target="all"):
    return store.enqueue(
        module="sync",
        kind="emby_sync",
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
    pipeline = PipelineStore(connection)
    task, _ = pipeline.create_task(subscription, 1, 2)
    pipeline.transition(task["id"], TaskState.SEARCHING, "search", "检索")
    pipeline.transition(
        task["id"], TaskState.AWAITING_SELECTION, "search", "等待人工"
    )
    services = SimpleNamespace(store=pipeline)
    jobs = JobStore(connection)
    read = JobReadModel(connection, services, jobs)

    result = read.list(module="media")
    item = next(row for row in result["items"] if row["domainTaskId"] == task["id"])
    assert item["id"] == f"media:{task['id']}"
    assert item["state"] == "waiting_user"
    assert connection.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0
    detail = read.detail(item["id"])
    assert detail["events"][-1]["toState"] == "awaiting_selection"


def test_parent_relations_are_split_into_blocking_and_related(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    job = enqueue(store, "relations")["job"]
    store.relate(job["id"], "resource_fetch", "fetch-1", "blocking", "标题查询")
    store.relate(job["id"], "pipeline_task", "task-1", "related", "S01E01")
    read = JobReadModel(
        connection, SimpleNamespace(store=PipelineStore(connection)), store
    )
    detail = read.detail(f"job:{job['id']}")
    assert detail["children"][0]["id"] == "fetch-1"
    assert detail["relatedTasks"][0]["id"] == "task-1"


def test_job_tracker_batch_preserves_order_deduplicates_and_reports_missing(tmp_path):
    connection = database(tmp_path)
    store = JobStore(connection)
    first = enqueue(store, "track-first")["job"]
    second = enqueue(store, "track-second")["job"]
    read = JobReadModel(
        connection, SimpleNamespace(store=PipelineStore(connection)), store
    )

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


def test_job_worker_runs_to_terminal_and_honors_safe_cancel(tmp_path):
    connection = database(tmp_path)

    class FakePipeline:
        def __init__(self):
            self.store = PipelineStore(connection)
            self.subscription_repo = SimpleNamespace(fetch_all=lambda: [])

        async def sync_library_and_prewarm(self, force=False):
            await asyncio.sleep(0.03)
            return {"items": 1, "force": force}

    async def scenario():
        center = JobCenter(
            connection, FakePipeline(),
            SimpleNamespace(),
        )
        center.start()
        try:
            completed_id = center.enqueue_emby_sync()["jobId"]
            for _ in range(100):
                if center.store.get(completed_id)["state"] == "succeeded":
                    break
                await asyncio.sleep(0.01)
            assert center.store.get(completed_id)["state"] == "succeeded"
            stages = [event["stage"] for event in center.store.events(completed_id)]
            assert {"connect", "fetch", "snapshot", "missing"} <= set(stages)

            cancelled_id = center.enqueue_emby_sync(
                source="manual", force=False
            )["jobId"]
            for _ in range(100):
                if center.store.get(cancelled_id)["state"] == "running":
                    center.store.request_cancel(cancelled_id)
                    break
                await asyncio.sleep(0.01)
            for _ in range(100):
                if center.store.get(cancelled_id)["state"] == "cancelled":
                    break
                await asyncio.sleep(0.01)
            assert center.store.get(cancelled_id)["state"] == "cancelled"
        finally:
            await center.stop()

    asyncio.run(scenario())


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
    pipeline_store = PipelineStore(connection)

    class FakePipeline:
        def __init__(self):
            self.subscription_repo = repo
            self.store = pipeline_store

        async def reconcile_subscription(self, item):
            _, created = pipeline_store.create_task(item, 1, 1)
            return {"created": int(created), "prewarmQueued": 0}

        async def sync_library_and_prewarm(self, force=False):
            return {}

    async def scenario():
        center = JobCenter(connection, FakePipeline(), SimpleNamespace())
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


def test_resource_link_check_and_permanent_recheck_restore_share(tmp_path):
    connection = database(tmp_path)
    resources = ResourceCatalog(connection)
    pipeline_store = PipelineStore(connection)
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

        async def _pansou_check(self, candidates):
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

        def _default_drive(self):
            return {"id": "drive"}, client

    async def scenario():
        center = JobCenter(connection, FakePipeline(), SimpleNamespace())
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

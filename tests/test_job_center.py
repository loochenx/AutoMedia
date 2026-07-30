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
        center = JobCenter(connection, SimpleNamespace(), SimpleNamespace())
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
        center = JobCenter(connection, SimpleNamespace(), SimpleNamespace())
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

    center = JobCenter(connection, SimpleNamespace(), Telegram())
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
    pipeline_store = PipelineStore(connection)
    resources = ResourceCatalog(connection)

    class FullPipeline:
        def __init__(self):
            self.subscription_repo = repo
            self.store = pipeline_store
            self.resources = resources

        async def sync_library_and_prewarm(self, force=False):
            return {"force": force}

        async def reconcile_subscription(self, item):
            pipeline_store.create_task(item, 1, 1)
            return {"created": 1}

        def prewarm_subscription(self, item, priority, reason, force):
            assert item["id"] == subscription["id"]
            resources.schedule_fetch(
                "pansou", item["title"], "tv", 1,
                priority=priority, reason=reason, force=force,
            )

        async def _process_resource_fetch(self):
            with connection:
                connection.execute(
                    """UPDATE resource_fetch_job
                          SET state = 'completed', completed_at = ?, updated_at = ?
                        WHERE state = 'pending'""",
                    (iso(), iso()),
                )

        def classify_collected_resources(self):
            return {"bindings": 0}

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
    center = JobCenter(connection, pipeline, telegram)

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

    assert center.enqueue_automation("emby.sync", "scheduled")["jobId"]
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

    read = JobReadModel(connection, pipeline, center.store)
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
        read.retry("resource:child")
    with pytest.raises(ValueError):
        read.cancel("telegram:child")
    connection.close()

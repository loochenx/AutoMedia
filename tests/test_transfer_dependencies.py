"""Run the transfer stage without constructing its parent pipeline engine."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
import weakref

import pytest

from app.config import AppConfig, AppPaths
from app.db import Database, SubscriptionRepo
from app.domain import TaskState, resource_url_hash
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.pipeline_transfer import TransferStage
from app.services.transfer_dependencies import TransferDependencies
from current_pipeline import engine_for


@pytest.fixture
def independent_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    Database.initialize()
    conn = Database.connect()
    store = PipelineStore(conn)
    subscriptions = SubscriptionRepo(conn)
    subscription = {"id": "independent-transfer", "title": "独立转存", "kind": "movie",
                    "tmdb_id": 991, "enabled": True, "start_episode": 1, "category": "电影"}
    subscriptions.add(subscription)
    task, _ = store.create_task(subscription, 0, 0)
    store.replace_candidates(task["id"], [{
        "title": "独立转存 1080p", "url": "https://115.com/s/independent",
        "high_confidence": True, "title_matched": True,
    }])
    store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    candidate = store.candidates(task["id"])[0]
    store.select_candidate(task["id"], candidate["id"], force=True)
    current = {"config": AppConfig(tempDir="/incoming")}

    async def offload(*args, **kwargs):
        assert not conn.in_transaction, "provider I/O must stay outside a write transaction"
        await asyncio.sleep(0)
        return {"type": "share", "provider_state": "pending", "provider_receive_id": "receive-test",
                "target_cid": "incoming", "provider_file_refs": []}

    client = SimpleNamespace(ensure_dir_id=AsyncMock(return_value="incoming"),
                             list=AsyncMock(return_value=[]), share_root_file_ids=AsyncMock(return_value=["file"]), offload=AsyncMock(side_effect=offload))
    drive = {"id": "test-drive", "name": "测试云盘"}
    dependencies = TransferDependencies(
        conn=conn, store=store, resources=ResourceCatalog(conn), get_config=lambda: current["config"],
        delivery_context=None, require_cloud_path=lambda *args: True,
        check_links=AsyncMock(return_value={resource_url_hash(candidate["transfer_url"]): {"state": "ok"}}),
        drive=lambda identifier: (drive, client),
        target_directory=lambda task: current["config"].tempDir,
        season_is_guessed=lambda task, candidate: False, check_season=AsyncMock(return_value=True),
        file_sizes=lambda files: [(item["id"], int(item.get("size") or 0)) for item in files],
        select_file=lambda task, files, transfer: files[0] if files else None,
        observed_wrong_season=lambda task, files: None,
    )
    yield TransferStage(dependencies), store.get_task(task["id"]), client, current
    conn.close()




def test_standalone_new_policy_requires_a_context_resolver_before_provider_io(independent_stage):
    stage, task, client, _current = independent_stage
    task = stage.store.set_fields(task["id"], completion_policy="asset_delivery_v1")
    with pytest.raises(ValueError, match="asset_delivery_context_unavailable"):
        asyncio.run(stage._submit_transfer(task))
    assert stage.store.get_task(task["id"]) == task
    client.ensure_dir_id.assert_not_awaited()
    client.offload.assert_not_awaited()


def test_one_stage_uses_reloaded_settings_for_its_next_directory_read(independent_stage):
    stage, _task, client, current = independent_stage
    asyncio.run(stage._snapshot_temp(client))
    current["config"] = AppConfig(tempDir="/replacement")
    asyncio.run(stage._snapshot_temp(client))
    assert client.list.await_args_list == [call("/incoming", strict=True, fresh=True), call("/replacement", strict=True, fresh=True)]


def test_context_rotation_across_await_blocks_submit_without_an_engine(independent_stage):
    stage, task, client, current = independent_stage
    context = SimpleNamespace(root_id="root-a", binding_version=1, drive_id="test-drive",
        temp_root="/incoming", transfer_target_dir="/incoming/movie", local_root="/media",
        cloud_root="/Media", version_intent="default")
    current["context"] = context

    async def rotate_during_read(*args):
        await asyncio.sleep(0)
        current["context"] = SimpleNamespace(**{**vars(context), "binding_version": 2})
        return {}

    task = stage.store.set_fields(task["id"], completion_policy="asset_delivery_v1", forced_candidate_id=None)
    stage = TransferStage(replace(stage.dependencies,
        delivery_context=lambda task: current["context"],
        check_links=rotate_during_read))
    asyncio.run(stage._submit_transfer(task))
    saved = stage.store.get_task(task["id"])
    assert saved["state"] == TaskState.PENDING_TRANSFER.value
    assert saved["delivery_hold_reason"] == "delivery_context_changed"
    assert stage.conn.execute("SELECT COUNT(*) FROM delivery_reservation").fetchone()[0] == 0
    client.ensure_dir_id.assert_not_awaited()
    client.offload.assert_not_awaited()


def test_engine_does_not_retain_stages_and_held_stage_observes_reload(tmp_path):
    conn, engine = engine_for(tmp_path)
    try:
        stage = engine.transfer
        engine.reload(AppConfig(tempDir="/new-settings"), None)
        client = SimpleNamespace(list=AsyncMock(return_value=[]))
        asyncio.run(stage._snapshot_temp(client))
        client.list.assert_awaited_once_with("/new-settings", strict=True, fresh=True)
        reference = weakref.ref(stage)
        del stage
        assert reference() is None
    finally:
        conn.close()

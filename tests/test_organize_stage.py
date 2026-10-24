"""Exercise the organize boundary with real persistence and no engine."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.pipeline_delivery_context import DeliveryContextError
from app.config import AppConfig, AppPaths
from app.db import Database, SubscriptionRepo
from app.domain import TaskState
from app.pipeline_store import PipelineStore
from app.services.local_media import remove_replaced_strm
from app.services.pipeline_organize import OrganizeDependencies, OrganizeStage


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediaauto.sqlite")
    Database.initialize()
    conn = Database.connect()
    store = PipelineStore(conn)
    subscription = {"id": "organize", "title": "独立整理", "tmdb_id": 991,
                    "kind": "movie", "enabled": True, "category": "电影"}
    SubscriptionRepo(conn).add(subscription)
    task, _ = store.create_task(subscription, 0, 0)
    task = store.set_fields(task["id"], state=TaskState.PENDING_ORGANIZE.value,
                            cloud_drive_id="drive", cloud_file_id="file",
                            cloud_path="/incoming/raw.mkv")

    async def organize(*args, **kwargs):
        assert not conn.in_transaction, "provider I/O must stay outside the write transaction"
        await asyncio.sleep(0)
        return {"cloudPath": "/Media/电影/独立整理/raw.mkv"}

    organizer = SimpleNamespace(organize_task_file=AsyncMock(side_effect=organize))
    dependencies = OrganizeDependencies(
        store=store, config=AppConfig(targetDir="/Media", localMediaRoot=str(tmp_path / "media")),
        organizer=organizer, delivery_context=lambda _: None,
        require_cloud_path=lambda *args: True, drive=lambda _: ({"id": "drive"}, object()),
        category=lambda _: "电影",
    )
    yield OrganizeStage(dependencies), task, organizer
    conn.close()


def test_standalone_organize_rejects_absent_context_before_provider_io(standalone):
    stage, task, organizer = standalone
    with pytest.raises(DeliveryContextError, match="delivery_context_invalid"):
        asyncio.run(stage.run(task))
    organizer.organize_task_file.assert_not_awaited()
    assert stage.store.get_task(task["id"]) == task


def test_invalid_delivery_context_does_not_start_cloud_organize(standalone):
    from dataclasses import replace

    stage, task, organizer = standalone

    def invalid_context(_):
        raise DeliveryContextError("delivery_context_changed")

    stage = OrganizeStage(replace(stage.dependencies, delivery_context=invalid_context))
    with pytest.raises(DeliveryContextError, match="delivery_context_changed"):
        asyncio.run(stage.run(task))
    organizer.organize_task_file.assert_not_awaited()
    assert stage.store.get_task(task["id"]) == task


def test_replaced_sidecar_cleanup_is_limited_to_the_configured_media_root(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    old = media / "电影" / "old.strm"
    old.parent.mkdir()
    old.write_text("old pointer")
    old.with_suffix(".nfo").write_text("old metadata")
    keep = old.with_name("keep.strm")
    keep.write_text("keep pointer")
    outside = tmp_path / "outside.strm"
    outside.write_text("outside pointer")
    (media / "escape").symlink_to(tmp_path, target_is_directory=True)

    remove_replaced_strm(str(media), "/Media", [
        "/Media/电影/old.mkv", "/incoming/keep.mkv", "/Media/../outside.mkv",
        "/Media/escape/outside.mkv",
    ])

    assert not old.exists() and not old.with_suffix(".nfo").exists()
    assert keep.read_text() == "keep pointer"
    assert outside.read_text() == "outside pointer"


def test_engine_builds_each_stage_from_current_configuration(tmp_path):
    from test_pipeline_engine import engine_for

    conn, engine = engine_for(tmp_path)
    try:
        before = engine.organize
        updated = AppConfig(targetDir="/changed", localMediaRoot=engine.config.localMediaRoot)
        engine.reload(updated, engine.tmdb)
        after = engine.organize
        assert after is not before
        assert after.config is updated
        assert after.store is engine.store
    finally:
        conn.close()

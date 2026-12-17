import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain import TaskState
from app.pipeline_store import iso, utcnow
from app.services.pan115 import CloudFile
from app.services.pipeline_transfer import TransferStage
from current_pipeline import engine_for, movie_subscription


@pytest.mark.parametrize("legacy_completed", [False, True])
@pytest.mark.parametrize("provider_folder_id", ["pack-1", "elsewhere-pack-1"])
def test_duplicate_offline_pack_requires_matching_folder_identity(
    monkeypatch, tmp_path, legacy_completed, provider_folder_id,
):
    conn, engine = engine_for(tmp_path)
    try:
        subscription = movie_subscription("existing-offline-pack")
        engine.subscription_repo.add(subscription)
        task, _ = engine.store.create_task(subscription, 0, 0)
        engine.store.replace_candidates(task["id"], [{
            "title": "测试电影",
            "url": "magnet:?xt=urn:btih:0123456789012345678901234567890123456789",
            "high_confidence": True, "season_matched": True, "episode_matched": True,
        }])
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])
        task = engine.store.get_task(task["id"])
        target = engine._transfer_target_dir(task)
        pack = f"{target}/测试电影全集"
        video = CloudFile("video-1", "测试电影.2026.mkv", f"{pack}/测试电影.2026.mkv", 1024, False)

        async def listed(path, *, strict, fresh):
            if path == target:
                return [CloudFile("pack-1", "测试电影全集", pack, 1024, True)]
            assert path == pack
            return [video]

        provider_ref = {"id": provider_folder_id, "name": "测试电影全集", "size": 1024}
        client = SimpleNamespace(
            ensure_dir_id=AsyncMock(return_value="incoming"),
            list=AsyncMock(side_effect=listed),
            share_root_file_ids=AsyncMock(return_value=["file"]),
            offload=AsyncMock(return_value={
                "type": "offline", "provider_state": "unknown",
                "provider_receive_id": "existing-download", "target_cid": "incoming",
            }),
            offline_task_status=AsyncMock(return_value={
                "state": "unknown", "providerReceiveId": "existing-download",
                "providerMessage": "下载成功", "providerFileRefs": [provider_ref],
            }),
        )
        monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, client))
        asyncio.run(engine._submit_transfer(task))
        transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
        assert engine.store.get_transfer(transfer_id)["submit_result"]["baselineIds"] == ["video-1"]
        if legacy_completed:
            engine.store.update_transfer(
                transfer_id, state="completed", receive_phase="completed",
                discovered_files=[{**provider_ref, "path": pack}],
                provider_file_refs=[provider_ref], stable_observations=2,
            )
        for _ in range(1 if legacy_completed else 3):
            engine.store.update_transfer(transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)))
            asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
        after = engine.store.get_task(task["id"])
        if provider_folder_id != "pack-1":
            assert after["cloud_file_id"] is None
            assert after["state"] == (
                TaskState.FAILED.value if legacy_completed else TaskState.TRANSFERRING.value
            )
            client.offload.assert_awaited_once()
            return
        assert after["state"] == TaskState.PENDING_ORGANIZE.value
        assert after["cloud_file_id"] == "video-1"
        assert [item["id"] for item in engine.store.get_transfer(transfer_id)["discovered_files"]] == ["video-1"]
        client.offload.assert_awaited_once()
    finally:
        conn.close()


def test_provider_folder_recovers_only_its_own_descendants():
    files = [
        {"id": "wanted", "path": "/incoming/pack/a.mkv", "name": "a.mkv"},
        {"id": "other", "path": "/incoming/pack-other/a.mkv", "name": "a.mkv"},
    ]
    assert TransferStage._provider_file_refs_to_files(
        [{"id": "folder", "name": "pack"}], "/incoming", files,
        {"folder": "/incoming/pack"},
    ) == [files[0]]
    # The same name or claimed path is not proof of the returned folder ID.
    assert TransferStage._provider_file_refs_to_files(
        [{"id": "elsewhere", "name": "pack", "path": "/incoming/pack"}],
        "/incoming", files, {"folder": "/incoming/pack"},
    ) == []
    # Folder identity survives a rename, without selecting its former namesake.
    assert TransferStage._provider_file_refs_to_files(
        [{"id": "folder", "name": "old-name"}], "/incoming", files,
        {"folder": "/incoming/pack"},
    ) == [files[0]]
    for ref in [
        {"id": "folder", "name": "empty"},
        {"id": "folder", "name": "incoming", "path": "/incoming"},
        {"id": "folder", "name": "incoming", "path": "/incoming/"},
        {"id": "folder", "name": "pack", "path": "/outside/pack"},
    ]:
        assert TransferStage._provider_file_refs_to_files([ref], "/incoming", files) == []


def test_folder_with_video_extension_cannot_become_a_video_when_walk_is_incomplete():
    assert TransferStage._provider_file_refs_to_files(
        [{"id": "folder", "name": "pack.mkv"}], "/incoming", [],
        {"folder": "/incoming/pack.mkv"},
    ) == []

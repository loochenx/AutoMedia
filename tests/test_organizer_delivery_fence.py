"""Provider-write fences for the opt-in asset-delivery organizer path."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.organizer import AutoOrganizer
from app.services.pan115 import CloudFile


TARGET = "/Media/电影/测试电影 (2026) {tmdb-901}"


def task() -> dict:
    return {
        "id": "task-1", "title": "测试电影", "tmdb_id": 901,
        "media_kind": "movie", "season": 0, "episode": 0,
    }


def drive(items: list[CloudFile]) -> Mock:
    value = Mock()
    value.ensure_dir_id = AsyncMock(return_value="target-cid")
    value.list = AsyncMock(return_value=items)
    value.delete_file_id = AsyncMock()
    value.rename_file = AsyncMock()
    value.move_file_id = AsyncMock()
    value.invalidate_directory_cache = Mock()
    return value


def organize(value: Mock, source: CloudFile, fence) -> dict:
    return asyncio.run(AutoOrganizer().organize_task_file(
        value, source, task(), "电影", "/Media",
        metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
        rule="size", side_effect_fence=fence,
    ))


def test_context_change_while_ensuring_directory_stops_before_following_write():
    value = drive([])
    active = True

    async def ensure(_path):
        nonlocal active
        active = False
        return "target-cid"

    value.ensure_dir_id.side_effect = ensure

    def fence():
        if not active:
            raise RuntimeError("task inactive")

    with pytest.raises(RuntimeError, match="task inactive"):
        organize(value, CloudFile(
            "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
        ), fence)
    value.list.assert_not_awaited()
    value.delete_file_id.assert_not_awaited()
    value.rename_file.assert_not_awaited()
    value.move_file_id.assert_not_awaited()


@pytest.mark.parametrize("incoming_size",[100,200,400])
def test_fill_stops_before_any_deletion(incoming_size):
    value=drive([CloudFile("library","old.mkv",f"{TARGET}/old.mkv",200,False,pickcode="p")])
    with pytest.raises(FileExistsError,match="洗版"):
        organize(value,CloudFile("source","raw.mkv","/incoming/raw.mkv",incoming_size,False,pickcode="p2"),lambda:None)
    value.delete_file_id.assert_not_awaited()
    value.move_file_id.assert_not_awaited()
    value.rename_file.assert_not_awaited()


@pytest.mark.parametrize("changed_during", ["rename", "move"])
def test_cancel_during_rename_or_move_never_advances_to_another_write(changed_during):
    value = drive([])
    active = True

    async def change(*_args):
        nonlocal active
        active = False

    method = "rename_file" if changed_during == "rename" else "move_file_id"
    getattr(value, method).side_effect = change

    def fence():
        if not active:
            raise RuntimeError("task inactive")

    with pytest.raises(RuntimeError, match="task inactive"):
        organize(value, CloudFile(
            "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
        ), fence)
    if changed_during == "rename":
        value.rename_file.assert_awaited_once()
        value.move_file_id.assert_not_awaited()
    else:
        value.rename_file.assert_awaited_once()
        value.move_file_id.assert_awaited_once()


@pytest.mark.parametrize("state",["missing","changed","unchanged","moved"])
@pytest.mark.parametrize("kept",[True,False])
def test_pre_upgrade_journal_with_deletions_cannot_resume(state,kept):
    source=CloudFile("source","raw.mkv","/incoming/raw.mkv",100,False,pickcode="p")
    value=drive([] if state=="missing" else [CloudFile("old","old.mkv",f"{TARGET}/old.mkv",
        300 if state=="changed" else 100,False,pickcode="old")])
    if state=="moved":
        value.list.return_value=[source]
    with pytest.raises(FileExistsError,match="替换"):
        asyncio.run(AutoOrganizer().organize_task_file(value,source,task(),"电影",
            prepared_intent={"targetFolder":TARGET,"deletions":[{"id":"old"}],"keptExisting":kept}))
    value.delete_file_id.assert_not_awaited()
    value.move_file_id.assert_not_awaited()
    value.rename_file.assert_not_awaited()


def test_resume_rejects_a_journal_that_lists_the_winner_for_deletion():
    library = CloudFile(
        "library", "测试电影.2026.mkv", f"{TARGET}/测试电影.2026.mkv",
        200, False, pickcode="pc-library",
    )
    source = {
        "id": "source", "name": "raw.mkv", "path": "/incoming/raw.mkv",
        "size": 100, "pickcode": "pc-source",
    }
    target = {
        "id": library.id, "name": library.name, "path": library.path,
        "size": library.size, "pickcode": library.pickcode,
    }
    intent = {
        "schema": 1, "transferJobId": "transfer-1", "source": source,
        "target": target, "targetFolder": TARGET, "rule": "size",
        "keptExisting": True,
        "decision": {
            "rule": "size", "axis": "体积",
            "kept": {"name": library.name, "size": 200, "origin": "library"},
            "removed": [{"name": "raw.mkv", "size": 100, "origin": "incoming"}],
        },
        "deletions": [target, source],
        "removed": [target["path"], source["path"]],
    }
    value = drive([library])
    with pytest.raises(FileExistsError, match="替换"):
        asyncio.run(AutoOrganizer().organize_task_file(
            drive_client=value,
            cloud_file=CloudFile(
                "source", "raw.mkv", "/incoming/raw.mkv", 0, False,
                pickcode="pc-source",
            ),
            task=task(), category="电影", target_dir="/Media",
            metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
            rule="size", side_effect_fence=lambda: None, prepared_intent=intent,
        ))
    value.delete_file_id.assert_not_awaited()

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


def test_cancel_during_delete_stops_before_any_later_provider_mutation():
    library = CloudFile(
        "library", "测试电影.2026.mkv", f"{TARGET}/测试电影.2026.mkv",
        200, False, pickcode="pc-library",
    )
    value = drive([library])
    active = True

    async def delete(_file_id, *_args):
        nonlocal active
        active = False

    value.delete_file_id.side_effect = delete

    def fence():
        if not active:
            raise RuntimeError("task inactive")

    with pytest.raises(RuntimeError, match="task inactive"):
        organize(value, CloudFile(
            "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
        ), fence)
    value.delete_file_id.assert_awaited_once_with("source")
    value.rename_file.assert_not_awaited()
    value.move_file_id.assert_not_awaited()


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


def test_kept_existing_returns_exact_source_target_and_decision_proof():
    library = CloudFile(
        "library", "测试电影.2026.mkv", f"{TARGET}/测试电影.2026.mkv",
        200, False, pickcode="pc-library",
    )
    result = organize(
        drive([library]),
        CloudFile("source", "raw.mkv", "/incoming/raw.mkv", 100, False,
                  pickcode="pc-source"),
        lambda: None,
    )
    assert result["organizerProof"] == {
        "schema": 1,
        "source": {"id": "source", "path": "/incoming/raw.mkv", "pickcode": "pc-source"},
        "target": {"id": "library", "path": library.path, "pickcode": "pc-library"},
        "targetFolder": TARGET,
        "rule": "size",
        "decision": result["decision"],
    }


def test_incoming_winner_resume_keeps_deleted_paths_and_original_decision():
    old = CloudFile(
        "old", "测试电影.2026.旧版.mkv", f"{TARGET}/测试电影.2026.旧版.mkv",
        50, False, pickcode="pc-old",
    )
    source = CloudFile(
        "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
    )
    active = True
    old_deleted = False
    renamed = False
    moved = False
    journal = None
    value = drive([])

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == TARGET:
            if moved:
                assert fresh
                name = "测试电影.2026.mkv"
                return [CloudFile(source.id, name, f"{TARGET}/{name}", source.size, False, pickcode=source.pickcode)]
            return [] if old_deleted else [old]
        if path == "/incoming" and not moved:
            name = "测试电影.2026.mkv" if renamed else source.name
            return [CloudFile(
                source.id, name, f"/incoming/{name}", source.size, False,
                pickcode=source.pickcode,
            )]
        return []

    async def delete(file_id, *_args):
        nonlocal active, old_deleted
        assert file_id == old.id
        old_deleted = True
        active = False

    async def rename(_file_id, _name):
        nonlocal renamed
        renamed = True

    async def move(_file_id, _target):
        nonlocal moved
        moved = True

    value.list.side_effect = listing
    value.delete_file_id.side_effect = delete
    value.rename_file.side_effect = rename
    value.move_file_id.side_effect = move

    def fence():
        if not active:
            raise RuntimeError("task inactive")

    def prepare(intent):
        nonlocal journal
        journal = {**intent, "transferJobId": "transfer-1"}
        return journal

    args = dict(
        drive_client=value, cloud_file=source, task=task(), category="电影",
        target_dir="/Media",
        metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
        rule="size", side_effect_fence=fence,
    )
    with pytest.raises(RuntimeError, match="task inactive"):
        asyncio.run(AutoOrganizer().organize_task_file(**args, prepare_intent=prepare))
    assert journal is not None and journal["removed"] == [old.path]
    original_decision = journal["decision"]

    active = True
    result = asyncio.run(AutoOrganizer().organize_task_file(
        **args, prepared_intent=journal,
    ))
    assert result["removed"] == [old.path]
    assert result["decision"] == original_decision
    assert renamed and moved
    assert value.delete_file_id.await_count == 1


def test_same_name_loser_delete_crash_then_resume_takeover():
    final_name = "测试电影.2026.mkv"
    old = CloudFile(
        "old", final_name, f"{TARGET}/{final_name}", 50, False, pickcode="pc-old",
    )
    source = CloudFile(
        "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
    )
    active = True
    deleted = False
    moved = False
    journal = None
    value = drive([])

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == TARGET:
            if moved:
                assert fresh
                name = "测试电影.2026.mkv"
                return [CloudFile(source.id, name, f"{TARGET}/{name}", source.size, False, pickcode=source.pickcode)]
            return [] if deleted else [old]
        if path == "/incoming" and not moved:
            return [source]
        return []

    async def delete(file_id, *_args):
        nonlocal active, deleted
        assert file_id == old.id
        deleted = True
        active = False

    async def move(_file_id, _target):
        nonlocal moved
        moved = True

    value.list.side_effect = listing
    value.delete_file_id.side_effect = delete
    value.move_file_id.side_effect = move

    def fence():
        if not active:
            raise RuntimeError("task inactive")

    def prepare(intent):
        nonlocal journal
        journal = {**intent, "transferJobId": "transfer-1"}
        return journal

    args = dict(
        drive_client=value, cloud_file=source, task=task(), category="电影",
        target_dir="/Media",
        metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
        rule="size", side_effect_fence=fence,
    )
    with pytest.raises(RuntimeError, match="task inactive"):
        asyncio.run(AutoOrganizer().organize_task_file(**args, prepare_intent=prepare))
    assert journal is not None and deleted and not moved

    active = True
    result = asyncio.run(AutoOrganizer().organize_task_file(
        **args, prepared_intent=journal,
    ))
    assert result["cloudPath"] == f"{TARGET}/{final_name}"
    assert moved and value.delete_file_id.await_count == 1


def test_same_name_loser_must_match_journal_before_delete():
    final_name = "测试电影.2026.mkv"
    changed = CloudFile(
        "old", final_name, f"{TARGET}/{final_name}", 51, False, pickcode="pc-old",
    )
    source = CloudFile(
        "source", "raw.mkv", "/incoming/raw.mkv", 100, False, pickcode="pc-source",
    )
    expected_old = {
        "id": "old", "name": final_name, "path": changed.path,
        "size": 50, "pickcode": "pc-old",
    }
    intent = {
        "schema": 1, "transferJobId": "transfer-1",
        "source": {
            "id": source.id, "name": source.name, "path": source.path,
            "size": source.size, "pickcode": source.pickcode,
        },
        "target": {
            "id": source.id, "name": final_name, "path": f"{TARGET}/{final_name}",
            "size": source.size, "pickcode": source.pickcode,
        },
        "targetFolder": TARGET, "rule": "size", "keptExisting": False,
        "decision": {
            "rule": "size", "axis": "体积",
            "kept": {"name": source.name, "size": source.size, "origin": "incoming"},
            "removed": [{"name": final_name, "size": 50, "origin": "library"}],
        },
        "deletions": [expected_old], "removed": [changed.path],
    }
    value = drive([])

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == TARGET:
            return [changed]
        if path == "/incoming":
            return [source]
        return []

    value.list.side_effect = listing
    with pytest.raises(ValueError, match="organizer_target_changed"):
        asyncio.run(AutoOrganizer().organize_task_file(
            drive_client=value, cloud_file=source, task=task(), category="电影",
            target_dir="/Media",
            metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
            rule="size", side_effect_fence=lambda: None, prepared_intent=intent,
        ))
    value.delete_file_id.assert_not_awaited()


@pytest.mark.parametrize("source_state", ["missing", "changed"])
def test_incoming_resume_validates_winner_before_deleting_library_copy(source_state):
    old = CloudFile(
        "old", "测试电影.2026.旧版.mkv", f"{TARGET}/测试电影.2026.旧版.mkv",
        50, False, pickcode="pc-old",
    )
    source = CloudFile(
        "source", "raw.mkv", "/incoming/raw.mkv",
        999 if source_state == "changed" else 100, False, pickcode="pc-source",
    )
    value = drive([])

    async def listing(path, strict=True, fresh=False):
        del strict
        if path == TARGET:
            return [old]
        if path == "/incoming" and source_state == "changed":
            return [source]
        return []

    value.list.side_effect = listing
    intent = {
        "schema": 1, "transferJobId": "transfer-1",
        "source": {
            "id": "source", "name": "raw.mkv", "path": "/incoming/raw.mkv",
            "size": 100, "pickcode": "pc-source",
        },
        "target": {
            "id": "source", "name": "测试电影.2026.mkv",
            "path": f"{TARGET}/测试电影.2026.mkv", "size": 100,
            "pickcode": "pc-source",
        },
        "targetFolder": TARGET, "rule": "size", "keptExisting": False,
        "decision": {
            "rule": "size", "axis": "体积",
            "kept": {"name": "raw.mkv", "size": 100, "origin": "incoming"},
            "removed": [{"name": old.name, "size": old.size, "origin": "library"}],
        },
        "deletions": [{
            "id": old.id, "name": old.name, "path": old.path,
            "size": old.size, "pickcode": old.pickcode,
        }],
        "removed": [old.path],
    }
    with pytest.raises(ValueError, match=f"organizer_source_{source_state}"):
        asyncio.run(AutoOrganizer().organize_task_file(
            drive_client=value, cloud_file=CloudFile(
                "source", "raw.mkv", "/incoming/raw.mkv", 0, False,
                pickcode="pc-source",
            ),
            task=task(), category="电影", target_dir="/Media",
            metadata={"title": "测试电影", "release_date": "2026-01-01", "tmdb_id": 901},
            rule="size", side_effect_fence=lambda: None, prepared_intent=intent,
        ))
    value.delete_file_id.assert_not_awaited()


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
    with pytest.raises(ValueError, match="organizer_intent_invalid"):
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

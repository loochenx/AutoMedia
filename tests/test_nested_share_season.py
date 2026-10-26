import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain import TaskState
from test_pipeline_engine import _guessed_candidate, _guessed_season_setup


@pytest.mark.parametrize("filename,expected", [
    ("一念永恒.S01E07.mkv", True),
    ("一念永恒.第7集.mkv", False),
    ("别的作品.S01E07.mkv", False),
])
def test_season_verification_reads_nested_files_without_inventing_a_season(
    tmp_path, filename, expected,
):
    conn, engine, _ = _guessed_season_setup(tmp_path)
    try:
        subscription = dict(engine.subscription_repo.fetch_all(True)[0])
        task, _ = engine.store.create_task(subscription, 1, 7)
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
        client = SimpleNamespace(
            share_root_names=AsyncMock(return_value=["动漫"]),
            walk_share=AsyncMock(return_value={
                "files": [{"fileId": "nested-1", "name": filename, "parents": ["动漫"]}],
                "truncated": None,
            }),
        )
        assert asyncio.run(engine._season_reads_right(
            engine.store.get_task(task["id"]), _guessed_candidate(conn), client,
        )) is expected
        assert client.walk_share.await_args.kwargs["max_directories"] == 20
        assert client.walk_share.await_args.kwargs["max_seconds"] == 30
        if not expected:
            assert engine.store.get_task(task["id"])["failure_code"] == "season_unknown"
    finally:
        conn.close()


def test_partial_listing_does_not_reclassify_the_entire_share(tmp_path):
    conn, engine, _ = _guessed_season_setup(tmp_path)
    try:
        subscription = dict(engine.subscription_repo.fetch_all(True)[0])
        task, _ = engine.store.create_task(subscription, 1, 7)
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
        client = SimpleNamespace(
            share_root_names=AsyncMock(return_value=["动漫"]),
            walk_share=AsyncMock(return_value={
                "files": [{"fileId": "nested-1", "name": "一念永恒.S03E07.mkv", "parents": []}],
                "truncated": "directory_limit",
            }),
        )
        assert asyncio.run(engine._season_reads_right(
            engine.store.get_task(task["id"]), _guessed_candidate(conn), client,
        )) is False
        assert engine.store.get_task(task["id"])["failure_code"] == "season_unknown"
        assert conn.execute("SELECT observed_source FROM resource_origin").fetchone()[0] is None
    finally:
        conn.close()

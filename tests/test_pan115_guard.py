import asyncio
import sqlite3
import time

import httpx
import pytest

from app.db import Database
from app.services.pan115 import (
    Pan115AccessCodeError, Pan115Client, Pan115ShareInvalidError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115RequestCoordinator


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "guard.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    return connection


def test_guard_serializes_and_applies_read_write_intervals(tmp_path, monkeypatch):
    clock = {"value": 100.0}
    calls = []

    async def fake_sleep(seconds):
        clock["value"] += seconds

    monkeypatch.setattr("app.services.pan115_guard.time.monotonic", lambda: clock["value"])
    monkeypatch.setattr("app.services.pan115_guard.asyncio.sleep", fake_sleep)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-spacing", database(tmp_path))
        async def operation(label):
            calls.append((label, clock["value"]))
            return label
        await coordinator.execute(lambda: operation("read-1"), kind="read")
        await coordinator.execute(lambda: operation("write"), kind="write")
        await coordinator.execute(lambda: operation("read-2"), kind="read")
        await coordinator.close()

    asyncio.run(scenario())
    assert calls[1][1] - calls[0][1] >= 3.0
    assert calls[2][1] - calls[1][1] >= 1.0


def test_access_code_error_is_not_classified_as_permanent(monkeypatch):
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://webapi.115.com/share/receive"),
        json={"state": False, "error": "提取码错误"},
    )

    async def fake_request(*args, **kwargs):
        return response

    async def scenario():
        client = Pan115Client("drive-bad-code", "115", {"cookie": "UID=test"})
        monkeypatch.setattr(client, "_request", fake_request)
        with pytest.raises(Pan115AccessCodeError):
            await client.share_receive("share-code", "wrong", "target-cid")

    asyncio.run(scenario())


def test_guard_opens_circuit_on_429_and_persists_state(tmp_path):
    connection = database(tmp_path)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-risk", connection)
        request = httpx.Request("GET", "https://webapi.115.com/files")
        response = httpx.Response(429, request=request, text="请求频繁")
        with pytest.raises(Pan115CircuitOpenError) as caught:
            await coordinator.execute(lambda: asyncio.sleep(0, result=response))
        assert 1700 <= caught.value.retry_after <= 1800
        with pytest.raises(Pan115CircuitOpenError):
            await coordinator.execute(lambda: asyncio.sleep(0, result="never"))
        row = connection.execute(
            "SELECT circuit_state, risk_count FROM pan115_runtime_state WHERE drive_id = ?",
            ("drive-risk",),
        ).fetchone()
        assert row["circuit_state"] == "open"
        assert row["risk_count"] == 1
        await coordinator.close()

    asyncio.run(scenario())


def test_guard_cache_can_be_invalidated_after_write(tmp_path):
    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-cache", database(tmp_path))
        calls = {"count": 0}

        async def operation():
            calls["count"] += 1
            return calls["count"]

        first = await coordinator.execute(operation, cache_key="list:42", cache_ttl=120)
        cached = await coordinator.execute(operation, cache_key="list:42", cache_ttl=120)
        coordinator.invalidate_cache("list:42")
        refreshed = await coordinator.execute(operation, cache_key="list:42", cache_ttl=120)
        await coordinator.close()
        return first, cached, refreshed

    assert asyncio.run(scenario()) == (1, 1, 2)


def test_expired_entries_leave_the_cache_instead_of_sitting_there_forever(tmp_path):
    """过期只让缓存不再命中，条目本身还占着内存。

    ``invalidate_*`` 是这里唯一的删除路径，而它们只删被写操作弄脏的那几个键。
    剩下的每一条都留着一整份 API 响应——一次目录列表最多 1000 个文件。目录换
    一个 cid、分享换一个 hash 就是一个新键，键空间跟着盘的内容只增不减。
    """

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-evict", database(tmp_path))
        coordinator.cache["list:old:0"] = (time.monotonic() - 1.0, ["过期了"])
        coordinator.cache["list:fresh:0"] = (time.monotonic() + 600.0, ["还新鲜"])

        async def operation():
            return "新结果"

        await coordinator.execute(operation, cache_key="list:new:0", cache_ttl=120)
        keys = sorted(coordinator.cache)
        await coordinator.close()
        return keys

    # 过期的那条被顺手清掉，没过期的和刚写进去的都还在。
    assert asyncio.run(scenario()) == ["list:fresh:0", "list:new:0"]


def test_dropping_a_directory_drops_every_page_of_it_and_only_it(tmp_path):
    """A listing is cached one key per page, so one key is never enough.

    Every write that touches a directory asks for its listing to be dropped.
    While that only dropped ``list:{cid}``, and the pages were stored under
    ``list:{cid}:{offset}``, nothing was ever dropped: the directory kept
    answering with the files it held before the write, for the whole 110s the
    pages were good for.
    """

    client = Pan115Client("drive-page-cache", "115", {"cookie": "UID=test"})
    guard = client.guard
    for key in ("list:42:0", "list:42:1000", "folders:42", "list:421:0", "list:4:0"):
        guard.cache[key] = (float("inf"), key)

    client.invalidate_directory_cache("42")

    assert sorted(guard.cache) == ["list:421:0", "list:4:0"]


def test_guard_does_not_cache_directory_failures_or_unparsed_success(tmp_path):
    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-dir-cache", database(tmp_path))
        responses = iter([
            {"state": False, "message": "不存在"},
            {"state": True, "data": {}},
            {"state": True, "data": {"cid": "safe-cid"}},
        ])
        calls = {"count": 0}

        async def operation():
            calls["count"] += 1
            return next(responses)

        def predicate(payload):
            return bool(
                isinstance(payload, dict)
                and payload.get("state")
                and isinstance(payload.get("data"), dict)
                and payload["data"].get("cid")
            )
        first = await coordinator.execute(
            operation, cache_key="dir-id:/Media", cache_ttl=600,
            cache_predicate=predicate,
        )
        second = await coordinator.execute(
            operation, cache_key="dir-id:/Media", cache_ttl=600,
            cache_predicate=predicate,
        )
        third = await coordinator.execute(
            operation, cache_key="dir-id:/Media", cache_ttl=600,
            cache_predicate=predicate,
        )
        cached = await coordinator.execute(
            operation, cache_key="dir-id:/Media", cache_ttl=600,
            cache_predicate=predicate,
        )
        await coordinator.close()
        return first, second, third, cached, calls["count"]

    first, second, third, cached, calls = asyncio.run(scenario())
    assert first["state"] is False
    assert second["data"] == {}
    assert third["data"]["cid"] == "safe-cid"
    assert cached == third
    assert calls == 3


def test_unavailable_share_never_enters_transfer_polling(monkeypatch):
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://webapi.115.com/share/receive"),
        json={"state": False, "error": "分享已取消"},
    )
    async def fake_request(*args, **kwargs):
        return response

    async def scenario():
        client = Pan115Client("drive-invalid-share", "115", {"cookie": "UID=test"})
        monkeypatch.setattr(client, "_request", fake_request)
        with pytest.raises(Pan115ShareInvalidError):
            await client.share_receive("share-code", "", "target-cid")

    asyncio.run(scenario())


def test_ambiguous_share_error_is_not_persistable_as_permanent(monkeypatch):
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://webapi.115.com/share/receive"),
        json={"state": False, "error": "参数错误或资源不存在"},
    )

    async def fake_request(*args, **kwargs):
        return response

    async def scenario():
        client = Pan115Client("drive-uncertain", "115", {"cookie": "UID=test"})
        monkeypatch.setattr(client, "_request", fake_request)
        with pytest.raises(Pan115ShareUncertainError):
            await client.share_receive("share-code", "", "target-cid")

    asyncio.run(scenario())


def test_read_only_share_validation_uses_guarded_snap_endpoint(monkeypatch):
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://webapi.115.com/share/snap"),
        json={"state": True, "data": {"count": 1}},
    )
    captured = {}

    async def fake_request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return response

    async def scenario():
        client = Pan115Client("drive-recheck", "115", {"cookie": "UID=test"})
        monkeypatch.setattr(client, "_request", fake_request)
        result = await client.validate_share(
            "https://115.com/s/share-code?password=2468"
        )
        assert result["state"] == "ok"

    asyncio.run(scenario())
    assert captured["method"] == "GET"
    assert captured["url"].endswith("/share/snap")
    assert captured["kind"] == "read"
    assert captured["priority"] == 10
    assert captured["params"]["receive_code"] == "2468"

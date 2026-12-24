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
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115PermanentError,
    Pan115RequestCoordinator,
    Pan115TransientError,
    safe_error_text,
)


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


def test_guard_bypass_cache_ignores_cached_and_inflight_results_but_stays_serial(
    tmp_path, monkeypatch,
):
    active = 0
    peak_active = 0
    calls = 0

    async def scenario():
        nonlocal active, peak_active, calls
        coordinator = Pan115RequestCoordinator("drive-fresh", database(tmp_path))
        monkeypatch.setattr(coordinator, "READ_INTERVAL", 0)
        loop = asyncio.get_running_loop()
        old_inflight = loop.create_future()
        old_inflight.set_result("old-inflight")
        coordinator.cache["list:42:0"] = (float("inf"), "old-cache")
        coordinator.inflight["list:42:0"] = old_inflight

        async def operation(label):
            nonlocal active, peak_active, calls
            calls += 1
            active += 1
            peak_active = max(peak_active, active)
            await asyncio.sleep(0)
            active -= 1
            return label

        results = await asyncio.gather(
            coordinator.execute(
                lambda: operation("fresh-1"),
                cache_key="list:42:0",
                cache_ttl=120,
                bypass_cache=True,
            ),
            coordinator.execute(
                lambda: operation("fresh-2"),
                cache_key="list:42:0",
                cache_ttl=120,
                bypass_cache=True,
            ),
        )
        assert coordinator.cache["list:42:0"][1] == "old-cache"
        assert coordinator.inflight["list:42:0"] is old_inflight
        coordinator.inflight.clear()
        await coordinator.close()
        return results

    assert asyncio.run(scenario()) == ["fresh-1", "fresh-2"]
    assert calls == 2
    assert peak_active == 1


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


def _fake_sleep_patch(monkeypatch):
    """退避是真的会等 5 秒和 15 秒的，测试里只关心它等了没有。"""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("app.services.pan115_guard.asyncio.sleep", fake_sleep)
    return slept


def test_server_errors_retry_and_never_reach_the_cache(tmp_path, monkeypatch):
    """5xx 要重试，而且失败的那份响应绝不能留在缓存里。

    改动之前 5xx 从协调器看是「成功」：它被原样写进缓存，接下来一整个 TTL 里
    每一次重试都直接拿到那份 5xx——用户连点几次重试，看到的是同一条错误，
    因为压根没有发出第二个请求。
    """
    slept = _fake_sleep_patch(monkeypatch)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-5xx", database(tmp_path))
        request = httpx.Request("GET", "https://webapi.115.com/files?pickcode=secret")
        calls = {"count": 0}

        async def operation():
            calls["count"] += 1
            return httpx.Response(503, request=request, text="server busy")

        with pytest.raises(Pan115TransientError) as caught:
            await coordinator.execute(operation, cache_key="list:9", cache_ttl=120)
        # 三次尝试之后才放弃，而不是第一次就抛。
        assert calls["count"] == 3
        assert "list:9" not in coordinator.cache

        # 缓存没被毒住：紧接着的一次请求是真的打出去的。
        async def recovered():
            calls["count"] += 1
            return httpx.Response(200, request=request, json={"state": True})

        again = await coordinator.execute(recovered, cache_key="list:9", cache_ttl=120)
        assert again.status_code == 200
        assert calls["count"] == 4
        await coordinator.close()
        return caught.value

    error = asyncio.run(scenario())
    assert error.status_code == 503
    # 端点留了下来，query 没有——那里面有 pickcode。
    assert error.endpoint == "webapi.115.com/files"
    assert "pickcode" not in safe_error_text(error)
    assert slept  # 两次退避确实等过


def test_client_errors_fail_immediately_and_carry_no_url(tmp_path, monkeypatch):
    """404 不该占用重试额度，也不该把整条 URL 带进错误文本。"""
    _fake_sleep_patch(monkeypatch)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-4xx", database(tmp_path))
        request = httpx.Request("POST", "https://proapi.115.com/files/delete?uid=42")
        calls = {"count": 0}

        async def operation():
            calls["count"] += 1
            return httpx.Response(404, request=request, text="not found")

        with pytest.raises(Pan115PermanentError) as caught:
            await coordinator.execute(operation, cache_key="delete:1", cache_ttl=60)
        assert calls["count"] == 1, "确定性错误重试多少次都是同一个回答"
        assert "delete:1" not in coordinator.cache
        await coordinator.close()
        return caught.value

    error = asyncio.run(scenario())
    assert error.status_code == 404
    assert error.code == "provider_rejected"
    text = safe_error_text(error)
    assert "uid=42" not in text and "http" not in text
    assert "404" in text


def test_circuit_duration_takes_the_longer_of_ours_and_115s(tmp_path):
    """115 说要等更久就听它的，说可以早点回来则不听。"""

    async def scenario(retry_after, drive):
        coordinator = Pan115RequestCoordinator(drive, database(tmp_path))
        request = httpx.Request("GET", "https://webapi.115.com/files")
        response = httpx.Response(
            429, request=request, text="请求频繁",
            headers={"Retry-After": retry_after},
        )
        with pytest.raises(Pan115CircuitOpenError) as caught:
            await coordinator.execute(lambda: asyncio.sleep(0, result=response))
        await coordinator.close()
        return caught.value.retry_after

    # 外部等待不能被本地定时器截短。
    assert asyncio.run(scenario("7200", "drive-longer")) == 7200
    assert asyncio.run(scenario("2400", "drive-middle")) == 2400
    # 115 只要求 60 秒：熔断下限是我们对账号安全的判断，不让它调低。
    assert 1700 <= asyncio.run(scenario("60", "drive-shorter")) <= 1800


def test_a_retry_after_on_a_5xx_is_not_a_risk_signal(tmp_path, monkeypatch):
    """带 Retry-After 的 503 是网关在抽风，不是 115 在风控。

    原来的判定是「405/429 **或者** 带 Retry-After」就算风控，于是一次网关
    超时就能换来 30 分钟熔断，把整个账号停在那儿。
    """
    _fake_sleep_patch(monkeypatch)
    connection = database(tmp_path)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-503-hint", connection)
        request = httpx.Request("GET", "https://webapi.115.com/files")

        async def operation():
            return httpx.Response(
                503, request=request, text="upstream busy",
                headers={"Retry-After": "30"},
            )

        with pytest.raises(Pan115TransientError):
            await coordinator.execute(operation)
        assert 29 <= coordinator.retry_after() <= 31, "保留网关等待，不计为 115 账号风控"
        assert coordinator.risk_count == 0
        await coordinator.close()

    asyncio.run(scenario())
    row = connection.execute(
        "SELECT circuit_state FROM pan115_runtime_state WHERE drive_id = ?",
        ("drive-503-hint",),
    ).fetchone()
    assert row["circuit_state"] == "closed"


def test_business_failures_stay_out_of_the_cache(tmp_path):
    """HTTP 200 + ``state: false`` 是失败，缓存它等于把失败钉死一整个 TTL。"""

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-business", database(tmp_path))
        request = httpx.Request("GET", "https://webapi.115.com/files")
        calls = {"count": 0}
        payloads = iter([{"state": False, "error": "操作失败"}, {"state": True, "data": []}])

        async def operation():
            calls["count"] += 1
            return httpx.Response(200, request=request, json=next(payloads))

        predicate = Pan115Client._cacheable_business_response
        first = await coordinator.execute(
            operation, cache_key="list:7", cache_ttl=110, cache_predicate=predicate,
        )
        second = await coordinator.execute(
            operation, cache_key="list:7", cache_ttl=110, cache_predicate=predicate,
        )
        await coordinator.close()
        return first.json(), second.json(), calls["count"]

    first, second, calls = asyncio.run(scenario())
    assert first["state"] is False
    assert second["state"] is True, "第二次是真的重新问了一遍"
    assert calls == 2


def test_file_names_in_a_listing_never_read_as_risk_or_logout(tmp_path):
    """风控和掉登录只看 115 自己说的话，不看它列出来的文件名。"""
    connection = database(tmp_path)

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-names", connection)
        request = httpx.Request("GET", "https://webapi.115.com/files")
        listing = {
            "state": True,
            "error": "",
            "name": "金融风控实战",
            "file_name": "未登录的访客",
            "data_title": "Risk Control",
            "data": [{"n": "金融风控实战.E01.mkv"}, {"n": "未登录的访客.S01E01.mkv"}],
            "path": [{"name": "Risk Control 2024"}],
        }
        response = await coordinator.execute(
            # ensure_ascii=False：正文里是原样的中文，原来的整段搜索正中这里。
            lambda: asyncio.sleep(0, result=httpx.Response(
                200, request=request,
                content=__import__("json").dumps(listing, ensure_ascii=False).encode(),
                headers={"content-type": "application/json"},
            ))
        )
        coordinator.inspect_payload(response.json())
        assert coordinator.retry_after() == 0
        assert coordinator.credential_valid is True

        with pytest.raises(Pan115CircuitOpenError):
            coordinator.inspect_payload({"state": False, "error": "操作过于频繁，请稍后再试"})
        await coordinator.close()

    asyncio.run(scenario())


def test_provider_risk_message_after_large_content_is_not_missed(tmp_path):
    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-late-message", database(tmp_path))
        response = httpx.Response(200, request=httpx.Request("GET", "https://webapi.115.com/files"),
                                  json={"data": ["x" * 3000], "error": "请求频繁"})
        with pytest.raises(Pan115CircuitOpenError):
            await coordinator.execute(lambda: asyncio.sleep(0, result=response))
        await coordinator.close()

    asyncio.run(scenario())


def test_a_provider_logout_message_still_marks_the_credential_invalid(tmp_path):
    from app.services.pan115_guard import Pan115CredentialError

    coordinator = Pan115RequestCoordinator("drive-logout", database(tmp_path))
    with pytest.raises(Pan115CredentialError):
        coordinator.inspect_payload({"state": False, "error": "登录已失效，请重新登录"})
    assert coordinator.credential_valid is False


def test_closing_the_coordinator_releases_the_request_in_flight(tmp_path):
    """改云盘配置会 reset 协调器；正在路上的那个请求不能永远等下去。"""

    async def scenario():
        coordinator = Pan115RequestCoordinator("drive-close", database(tmp_path))
        started = asyncio.Event()

        async def slow():
            started.set()
            await asyncio.sleep(60)

        caller = asyncio.create_task(coordinator.execute(slow, kind="write"))
        await started.wait()
        await coordinator.close()
        with pytest.raises(RuntimeError, match="coordinator stopped"):
            await asyncio.wait_for(caller, 2)

    asyncio.run(scenario())


def test_the_registry_never_borrows_a_callers_connection(tmp_path):
    """协调器比调用方活得久：借来的请求级连接在请求结束时就关了。"""
    from app.services.pan115_guard import Pan115GuardRegistry

    async def scenario():
        borrowed = database(tmp_path)
        coordinator = Pan115GuardRegistry.get("drive-own-conn", conn=borrowed)
        try:
            assert coordinator.conn is not borrowed
            borrowed.close()
            assert await coordinator.execute(lambda: asyncio.sleep(0, result="ok")) == "ok"
        finally:
            await Pan115GuardRegistry.reset("drive-own-conn")

    asyncio.run(scenario())


def test_coordinator_does_not_repeat_an_unconfirmed_write(tmp_path, monkeypatch):
    calls = 0

    async def submit():
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("response unavailable")

    async def scenario():
        conn = database(tmp_path)
        coordinator = Pan115RequestCoordinator("write-timeout", conn)
        monkeypatch.setattr(coordinator, "RETRY_DELAYS", (0, 0))
        try:
            with pytest.raises(httpx.ReadTimeout):
                await coordinator.execute(submit, kind="write")
        finally:
            await coordinator.close()
            conn.close()
    asyncio.run(scenario())
    assert calls == 1


def test_queued_read_stops_after_provider_invalidates_credentials(tmp_path, monkeypatch):
    from app.services.pan115_guard import Pan115CredentialError

    async def scenario():
        conn = database(tmp_path)
        coordinator = Pan115RequestCoordinator("queue-logout", conn)
        monkeypatch.setattr(coordinator, "READ_INTERVAL", 0)
        started, release = asyncio.Event(), asyncio.Event()

        async def expired():
            started.set()
            await release.wait()
            return httpx.Response(200, request=httpx.Request("GET", "https://example.test/files"),
                                  json={"state": False, "msg": "登录已失效"})

        async def pending():
            pytest.fail("queued request reached provider after logout")

        try:
            first = asyncio.create_task(coordinator.execute(expired, authenticated=True))
            await started.wait()
            second = asyncio.create_task(coordinator.execute(pending))
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
            assert all(isinstance(result, Pan115CredentialError) for result in results)
            assert coordinator.credential_valid is False
        finally:
            await coordinator.close()
            conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["inf", "-inf", "NaN", "1e999", "-5"])
def test_bad_retry_after_cannot_strand_guard_or_lower_local_protection(tmp_path, monkeypatch, value):
    slept = _fake_sleep_patch(monkeypatch)

    async def scenario():
        guard = Pan115RequestCoordinator("limits", database(tmp_path))
        guard.READ_INTERVAL = 0
        try:
            async def unavailable():
                return httpx.Response(503, headers={"Retry-After": value})

            async def limited():
                return httpx.Response(429, headers={"Retry-After": value})

            async with asyncio.timeout(2):
                with pytest.raises(Pan115TransientError):
                    await guard.execute(unavailable)
                assert len(slept) == 2
                assert all(0 < delay <= 16 for delay in slept)
                with pytest.raises(Pan115CircuitOpenError) as caught:
                    await guard.execute(limited)
                assert caught.value.retry_after == 1800
                guard.circuit_until = None
                with pytest.raises(Pan115CircuitOpenError) as repeated:
                    await guard.execute(limited)
                assert repeated.value.retry_after == 7200
                assert not guard.worker_task.done()
        finally:
            await guard.close()
    asyncio.run(scenario())


def test_guard_reuses_connections_but_never_cookies_across_requests(tmp_path, monkeypatch):
    from app.services import pan115

    opened, seen = [], []

    def respond(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, json={"state": True}, headers={"Set-Cookie": "remote=unexpected"})

    def factory(proxy, *, direct):
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        opened.append((proxy, direct, client))
        return client

    monkeypatch.setattr(pan115, "get_httpx_client", factory)

    async def scenario():
        guard = Pan115RequestCoordinator("pooled", database(tmp_path))
        guard.READ_INTERVAL = 0
        monkeypatch.setattr(pan115.Pan115GuardRegistry, "get", lambda *a, **kw: guard)
        first = Pan115Client("pooled", "115", {})
        second = Pan115Client("pooled", "115", {})
        url = "https://webapi.115.com/files"
        try:
            await first._request("GET", url, headers={"Cookie": "account=first"})
            await second._request("GET", url)
            assert len(opened) == 1 and seen == ["account=first", None]
            second.proxy = "http://proxy.test"
            await second._request("GET", url)
            assert opened[0][2].is_closed
            second.proxy, second.direct = None, True
            await second._request("GET", url)
            assert [(proxy, direct) for proxy, direct, _ in opened] == [
                (None, False), ("http://proxy.test", False), (None, True),
            ]
        finally:
            await guard.close()
        assert all(client.is_closed for _, _, client in opened)
    asyncio.run(scenario())


def test_guard_persistence_error_does_not_lose_write_result_or_risk(tmp_path, monkeypatch):
    async def scenario():
        guard = Pan115RequestCoordinator("busy", database(tmp_path))
        guard.READ_INTERVAL = 0

        def locked():
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(guard, "_persist_state", locked)
        calls = []

        async def write():
            calls.append(1)
            return "accepted"

        try:
            async with asyncio.timeout(2):
                assert await guard.execute(write, kind="write") == "accepted"
                assert calls == [1]
                with pytest.raises(Pan115CircuitOpenError):
                    await guard.execute(lambda: asyncio.sleep(0, result=httpx.Response(429)))
                assert not guard.worker_task.done() and guard.retry_after() > 0
        finally:
            await guard.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [429, 503])
def test_provider_deadline_blocks_other_requests_across_restart_until_exact_boundary(tmp_path, monkeypatch, status):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    from app.services import pan115_guard

    conn = database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(pan115_guard, "utcnow", lambda: clock[0])
    calls = []

    async def operation():
        calls.append(clock[0])
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": format_datetime(start + timedelta(days=1), usegmt=True)})
        return "success"

    async def scenario():
        guard = Pan115RequestCoordinator("limited", conn)
        with pytest.raises(Pan115CircuitOpenError if status == 429 else Pan115TransientError):
            await guard.execute(operation, kind="write")
        await guard.close()
        clock[0] += timedelta(seconds=3601)
        guard = Pan115RequestCoordinator("limited", conn)
        try:
            for instant in (clock[0], start + timedelta(days=1, microseconds=-1)):
                clock[0] = instant
                with pytest.raises(Pan115CircuitOpenError):
                    await guard.execute(operation)
            assert calls == [start]
            clock[0] = start + timedelta(days=1)
            assert await guard.execute(operation) == "success"
            assert calls == [start, clock[0]]
        finally:
            await guard.close()
            conn.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["1e99", "9" * 5000], ids=["legacy-scientific", "large-integer"])
def test_unrepresentable_115_wait_persists_without_repeating_write(tmp_path, value):
    conn = database(tmp_path)
    calls = []

    async def once():
        calls.append(1)
        return httpx.Response(503, headers={"Retry-After": value})

    async def verify():
        guard = Pan115RequestCoordinator("large-delay", conn)
        with pytest.raises(Pan115TransientError):
            await guard.execute(once, kind="write")
        await guard.close()
        guard = Pan115RequestCoordinator("large-delay", conn)
        try:
            assert guard.circuit_until.year == 9999
            with pytest.raises(Pan115CircuitOpenError):
                await guard.execute(once, kind="write")
            assert calls == [1]
        finally:
            await guard.close()
            conn.close()
    asyncio.run(verify())

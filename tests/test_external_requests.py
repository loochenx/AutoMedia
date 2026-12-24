import asyncio
import socket
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts.external_sources import ExternalSourceTest
from app.pipeline_store import utcnow
from app.services.external_feed import ExternalSourceError, FeedClient, _retry_after
from app.services.http_clients import ClientSlot, service_clients
from app.services.notify import retry_after_seconds, telegram_retry_after_seconds
from app.services.pansou import PansouSearchEngine, PansouSearchError


@pytest.mark.parametrize("raw", ["7200", "86400", "9999999999", "9" * 5000, "Wed, 31 Dec 9999 23:59:59 GMT"])
def test_provider_not_before_preserved_without_datetime_overflow(raw):
    from app.retry_after import MAX_SECONDS
    seconds = retry_after_seconds(raw)
    assert telegram_retry_after_seconds(httpx.Response(429), {"parameters": {"retry_after": raw}}) == seconds
    deadline = datetime.fromisoformat(_retry_after(raw))
    if len(raw) > 128:
        assert deadline == datetime.max.replace(tzinfo=timezone.utc)
        assert seconds == MAX_SECONDS
    elif raw.isdigit():
        assert seconds == int(raw)
        assert abs((deadline - utcnow()).total_seconds() - seconds) < 2
    else:
        assert deadline.year == 9999 and seconds > 86400
    assert retry_after_seconds("inf") == 0
    assert _retry_after("inf") is None


def test_both_pansou_rate_limits_handle_large_valid_numbers():
    from app.retry_after import MAX_SECONDS
    def respond(request):
        return httpx.Response(429, headers={"Retry-After": "9" * 5000})

    async def scenario():
        engine = PansouSearchEngine("https://example.test", transport=httpx.MockTransport(respond))
        for method, arg in ((engine.search, "test"), (engine.check_links, [{"url": "https://example.test/1"}])):
            with pytest.raises(PansouSearchError) as caught:
                await method(arg)
            assert caught.value.retry_after == MAX_SECONDS
    asyncio.run(scenario())


def test_lifespan_reuses_clients_without_reusing_authorization(monkeypatch):
    opened, headers = [], []

    def respond(request):
        headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json={})

    def create(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        opened.append(client)
        return client

    monkeypatch.setattr(PansouSearchEngine, "_client", create)

    async def scenario():
        async with service_clients():
            await PansouSearchEngine("https://example.test", token="first").health()
            await PansouSearchEngine("https://other.test").health()
            assert len(opened) == 1 and not opened[0].is_closed
            assert headers == ["Bearer first", None]
        assert opened[0].is_closed

        slot = ClientSlot()
        async with slot.borrow("old", httpx.AsyncClient) as old:
            async with slot.borrow("new", httpx.AsyncClient) as new:
                assert new is not old and not old.is_closed
        assert old.is_closed and not new.is_closed
        await slot.close()
        assert new.is_closed

    asyncio.run(scenario())


@pytest.mark.parametrize("special", ["169.254.169.254", "::ffff:169.254.169.254", "fe80::1", "0.0.0.0", "224.0.0.1"])
def test_feed_rejects_mixed_special_dns_answers_before_network(monkeypatch, special):
    async def scenario():
        answer = (socket.AF_INET6, 1, 6, "", (special, 443, 0, 0)) if ":" in special else (
            socket.AF_INET, 1, 6, "", (special, 443))
        dns = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("192.168.1.1", 443)), answer])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        send = AsyncMock()
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        for proxy in (None, "http://proxy.test"):
            feed = FeedClient(ExternalSourceTest(kind="rss", url="https://feed.test/rss"), proxy, None)
            with pytest.raises(ExternalSourceError) as caught:
                await feed.poll()
            assert caught.value.code == "invalid_address"
        send.assert_not_awaited()

    asyncio.run(scenario())


def test_feed_pins_direct_nas_address_preserving_host_and_tls(monkeypatch):
    async def scenario():
        dns = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("192.168.1.1", 8443))])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        send = AsyncMock(return_value=httpx.Response(304))
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        feed = FeedClient(ExternalSourceTest(kind="rss", url="https://nas.test:8443/rss"), None, None)
        assert await feed.poll(etag="tag") is None
        dns.assert_awaited_once()
        request = send.await_args.kwargs["request"]
        assert str(request.url) == "https://192.168.1.1:8443/rss"
        assert request.headers["host"] == "nas.test:8443"
        assert request.extensions["sni_hostname"] == "nas.test"
    asyncio.run(scenario())


@pytest.mark.parametrize("first,expected_count,code", [
    (httpx.ConnectError("offline"), 2, None),
    (httpx.ConnectTimeout("unreachable"), 2, None),
    (httpx.ReadTimeout("read"), 1, "unavailable"),
    (httpx.Response(503), 1, "unavailable"),
    (httpx.Response(429), 1, "rate_limited"),
    (httpx.Response(401), 1, "unauthorized"),
])
def test_feed_retries_only_connect_failure_on_original_validated_addresses(monkeypatch, first, expected_count, code):
    async def scenario():
        dns = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", (ip, 443))
                                     for ip in ["192.168.10.1", "192.168.10.1", "192.168.10.2"]])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        send = AsyncMock(side_effect=[first, httpx.Response(304)])
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        feed = FeedClient(ExternalSourceTest(kind="rss", url="https://nas.test/rss", token="fixture-token"), None, None)
        if code:
            with pytest.raises(ExternalSourceError) as caught:
                await feed.poll(etag="same")
            assert caught.value.code == code
        else:
            assert await feed.poll(etag="same") is None
        dns.assert_awaited_once()
        requests = [call.kwargs["request"] for call in send.await_args_list]
        assert [r.url.host for r in requests] == ["192.168.10.1", "192.168.10.2"][:expected_count]
        assert all(r.headers["Host"] == "nas.test" and r.extensions["sni_hostname"] == "nas.test" for r in requests)
        assert all(r.headers["authorization"] == "Bearer fixture-token" for r in requests)
    asyncio.run(scenario())


def test_sleep_slices_do_not_return_to_caller_until_entire_wait_has_elapsed(monkeypatch):
    from app.retry_after import sleep_backoff
    sleeps = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleeps)
    asyncio.run(sleep_backoff(7210))
    assert [call.args[0] for call in sleeps.await_args_list] == [3600, 3600, 10]
    sleeps.reset_mock()
    sleeps.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sleep_backoff(999999999))
    sleeps.assert_awaited_once_with(3600)


def test_feed_fallback_preserves_one_total_timeout(monkeypatch):
    async def scenario():
        from unittest.mock import Mock

        dns = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", (ip, 443))
                                     for ip in ("192.168.10.1", "192.168.10.2", "192.168.10.3")])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        entered = []
        first = True

        async def send(_self, *, request, **kwargs):
            nonlocal first
            entered.append(request.url.host)
            if first:
                first = False
                raise httpx.ConnectError("first address unavailable")
            timer.reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        timer = asyncio.timeout(None)
        budget = Mock(return_value=timer)
        monkeypatch.setattr(asyncio, "timeout", budget)
        feed = FeedClient(ExternalSourceTest(kind="rss", url="https://nas.test/rss"), None, None)
        with pytest.raises(ExternalSourceError) as caught:
            await feed.poll(etag="same")
        assert caught.value.code == "unavailable" and entered == ["192.168.10.1", "192.168.10.2"]
        budget.assert_called_once_with(30)
        dns.assert_awaited_once()

    asyncio.run(scenario())

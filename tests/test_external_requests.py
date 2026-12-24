import asyncio
import socket
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts.external_sources import ExternalSourceTest
from app.pipeline_store import utcnow
from app.services.external_feed import ExternalSourceError, FeedClient, _retry_after
from app.services.http_clients import ClientSlot, service_clients
from app.services.notify import retry_after_seconds, telegram_retry_after_seconds
from app.services.pansou import PansouSearchEngine, PansouSearchError


@pytest.mark.parametrize("raw", ["9999999999", "9" * 5000, "Wed, 31 Dec 9999 23:59:59 GMT"])
def test_retry_after_bounds_headers_dates_and_telegram_body(raw):
    assert retry_after_seconds(raw) == 3600
    assert telegram_retry_after_seconds(httpx.Response(429), {"parameters": {"retry_after": raw}}) == 3600
    now = utcnow()
    assert now + timedelta(seconds=3599) <= datetime.fromisoformat(_retry_after(raw)) <= utcnow() + timedelta(hours=1)
    assert retry_after_seconds("inf") == 0
    assert _retry_after("inf") is None


def test_both_pansou_rate_limits_are_bounded():
    def respond(request):
        return httpx.Response(429, headers={"Retry-After": "9" * 5000})

    async def scenario():
        engine = PansouSearchEngine("https://example.test", transport=httpx.MockTransport(respond))
        for method, arg in ((engine.search, "test"), (engine.check_links, [{"url": "https://example.test/1"}])):
            with pytest.raises(PansouSearchError) as caught:
                await method(arg)
            assert caught.value.retry_after == 3600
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

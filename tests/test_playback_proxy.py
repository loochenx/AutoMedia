import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app.services import playback_proxy


def _patched_client(monkeypatch, handler):
    """Route the proxy's outbound calls into ``handler`` and record them."""
    seen = {}

    def factory():
        def wrapped(request: httpx.Request) -> httpx.Response:
            seen["headers"] = dict(request.headers)
            seen["url"] = str(request.url)
            seen["method"] = request.method
            return handler(request)

        return httpx.AsyncClient(
            transport=httpx.MockTransport(wrapped), follow_redirects=True
        )

    monkeypatch.setattr(playback_proxy, "_client", factory)
    return seen


def _relay(url, headers):
    """Run the streaming relay and collect the body it hands the player."""

    async def run():
        response = await playback_proxy.stream(url, headers)
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        return response, body

    return asyncio.run(run())


def test_stream_relays_the_body_and_the_range_headers(monkeypatch):
    def handler(request):
        return httpx.Response(
            206,
            headers={
                "content-type": "video/x-matroska",
                "content-range": "bytes 0-3/9",
                "content-length": "4",
                "accept-ranges": "bytes",
                # Not in the passthrough list: an upstream cookie must not
                # follow the bytes back out to the player.
                "set-cookie": "session=leak",
            },
            content=b"abcd",
        )

    seen = _patched_client(monkeypatch, handler)
    response, body = _relay(
        "https://cdn.invalid/x.mkv",
        {"range": "bytes=0-3", "user-agent": "", "cookie": "private"},
    )

    assert response.status_code == 206
    assert body == b"abcd"
    assert response.headers["content-range"] == "bytes 0-3/9"
    assert response.headers["accept-ranges"] == "bytes"
    assert "set-cookie" not in response.headers
    # 115 按 UA 绑定直链，转发这一侧必须始终用同一个 UA。
    assert seen["headers"]["user-agent"] == playback_proxy.PROXY_USER_AGENT
    assert seen["headers"]["range"] == "bytes=0-3"
    # 压缩会打乱播放器 seek 依赖的字节偏移。
    assert seen["headers"]["accept-encoding"] == "identity"
    # 调用方的 Cookie 不该被带去 CDN。
    assert "cookie" not in seen["headers"]


def test_stream_reports_an_upstream_refusal_as_a_gateway_error(monkeypatch):
    _patched_client(monkeypatch, lambda request: httpx.Response(403, content=b"no"))

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(playback_proxy.stream("https://cdn.invalid/x.mkv", {}))
    assert excinfo.value.status_code == 502


def test_probe_answers_a_head_without_a_body(monkeypatch):
    seen = _patched_client(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-length": "9", "accept-ranges": "bytes"}
        ),
    )
    response = asyncio.run(playback_proxy.probe("https://cdn.invalid/x.mkv", {}))

    assert seen["method"] == "HEAD"
    assert response.status_code == 200
    assert response.headers["content-length"] == "9"
    assert response.body == b""


def test_probe_reports_an_upstream_refusal_as_a_gateway_error(monkeypatch):
    _patched_client(monkeypatch, lambda request: httpx.Response(403))

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(playback_proxy.probe("https://cdn.invalid/x.mkv", {}))
    assert excinfo.value.status_code == 502

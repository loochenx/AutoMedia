"""Streaming fallback for players that cannot follow a 115 direct link.

115 issues a download URL bound to the exact User-Agent that asked for it, and
its CDN answers 403 to any request whose User-Agent differs — an empty one
never matches, not even a link issued to an empty one.  Emby fetches a remote
.strm server-side through its own HTTP client, which sends no User-Agent at
all, so a 307 to that URL can only ever become a 403.  Those callers get the
bytes from us instead, fetched under a User-Agent we control on both ends.
"""

import logging
from typing import AsyncIterator, Dict, Mapping

import httpx
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger("strm")

# The link is issued to this agent and then fetched with it; the two sides
# have to stay identical or 115 rejects the download.
PROXY_USER_AGENT = "MediaAuto/1.0"

CHUNK_SIZE = 1 << 16
# Range and If-Range carry the player's seek; every other request header is
# ours to decide, and forwarding them would only leak the caller's identity.
_REQUEST_HEADERS = ("range", "if-range")
_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
)


def _upstream_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    # identity: a compressed video stream saves nothing and would break the
    # byte offsets the player is seeking against.
    upstream = {"User-Agent": PROXY_USER_AGENT, "Accept-Encoding": "identity"}
    for name in _REQUEST_HEADERS:
        value = headers.get(name)
        if value:
            upstream[name] = value
    return upstream


def _passthrough_headers(upstream: httpx.Response) -> Dict[str, str]:
    return {
        name: upstream.headers[name]
        for name in _RESPONSE_HEADERS
        if name in upstream.headers
    }


def _client() -> httpx.AsyncClient:
    # No proxy: the CDN is domestic, and pushing a 4K stream through the
    # outbound HTTP proxy would be slow for no gain.
    return httpx.AsyncClient(
        follow_redirects=True,
        trust_env=False,
        timeout=httpx.Timeout(30.0, read=120.0),
    )


def _refuse(status_code: int) -> HTTPException:
    logger.error("Upstream refused the playback link: %s", status_code)
    return HTTPException(502, "播放直链不可用")


async def probe(url: str, headers: Mapping[str, str]) -> Response:
    """Answer a HEAD probe from the CDN without opening a stream."""
    async with _client() as client:
        upstream = await client.head(url, headers=_upstream_headers(headers))
    if upstream.status_code >= 400:
        raise _refuse(upstream.status_code)
    return Response(
        status_code=upstream.status_code,
        headers=_passthrough_headers(upstream),
    )


async def stream(url: str, headers: Mapping[str, str]) -> StreamingResponse:
    """Relay the CDN response body to a caller that cannot fetch it itself."""
    client = _client()
    context = client.stream("GET", url, headers=_upstream_headers(headers))
    try:
        upstream = await context.__aenter__()
    except Exception:
        await client.aclose()
        raise
    if upstream.status_code >= 400:
        await context.__aexit__(None, None, None)
        await client.aclose()
        raise _refuse(upstream.status_code)

    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_bytes(CHUNK_SIZE):
                yield chunk
        finally:
            # A seeking player abandons connections constantly; the socket and
            # the client have to go with them or the pool leaks one per seek.
            await context.__aexit__(None, None, None)
            await client.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        headers=_passthrough_headers(upstream),
    )

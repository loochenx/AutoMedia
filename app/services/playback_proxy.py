"""Streaming fallback for players that cannot follow a 115 direct link.

115 issues a download URL bound to the exact User-Agent that asked for it, and
its CDN answers 403 to any request whose User-Agent differs — an empty one
never matches, not even a link issued to an empty one.  播放器 fetches a remote
.strm server-side through its own HTTP client, which sends no User-Agent at
all, so a 307 to that URL can only ever become a 403.  Those callers get the
bytes from us instead, fetched under a User-Agent we control on both ends.
"""

import logging
from typing import AsyncIterator, Dict, Mapping

import anyio
import httpx
from starlette.types import Receive, Scope, Send
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger("strm")

# The link is issued to this agent and then fetched with it; the two sides
# have to stay identical or 115 rejects the download.
PROXY_USER_AGENT = "AutoMedia/1.0"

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


class Upstream:
    """An open upstream response together with everything that must close with it."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
    ) -> None:
        self.client = client
        self.response = response
        self._closed = False

    async def aclose(self) -> None:
        # Closing runs from a generator that is itself being torn down, and a
        # player that seeks fast enough can reach here twice; both have to be
        # harmless.
        if self._closed:
            return
        self._closed = True
        with anyio.CancelScope(shield=True):
            try:
                await self.response.aclose()
            finally:
                await self.client.aclose()

    def body(self) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in self.response.aiter_bytes(CHUNK_SIZE):
                    yield chunk
            finally:
                # A seeking player abandons connections constantly; the socket
                # and the client have to go with them or the pool leaks one
                # per seek.
                await self.aclose()

        return chunks()


async def open_upstream(
    method: str, url: str, headers: Mapping[str, str]
) -> Upstream:
    """Start an upstream request, leaving the status for the caller to judge.

    The relay treats any 4xx as a dead link, but a transparent forwarder has to
    pass 播放器's own 401 or 404 back verbatim, so the check cannot live here.

    ``client.send`` rather than ``client.stream``: the latter hands back an
    async context manager, and closing it from inside the body generator's
    ``finally`` re-enters the very generator that is being torn down —
    "anext(): asynchronous generator is already running", after which the
    socket is never released.  A plain response closes with an await.
    """
    client = _client()
    request = client.build_request(method, url, headers=dict(headers))
    try:
        response = await client.send(request, stream=True)
    except BaseException:
        with anyio.CancelScope(shield=True):
            await client.aclose()
        raise
    return Upstream(client, response)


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


class PlaybackStream(StreamingResponse):
    def __init__(self, upstream: Upstream):
        self.upstream = upstream
        super().__init__(upstream.body(), status_code=upstream.response.status_code,
                         headers=_passthrough_headers(upstream.response))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.upstream.aclose()


async def stream(url: str, headers: Mapping[str, str]) -> StreamingResponse:
    """Relay the CDN response body to a caller that cannot fetch it itself."""
    upstream = await open_upstream("GET", url, _upstream_headers(headers))
    if upstream.response.status_code >= 400:
        await upstream.aclose()
        raise _refuse(upstream.response.status_code)
    return PlaybackStream(upstream)

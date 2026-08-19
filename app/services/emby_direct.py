"""Hand an Emby client the 115 download link instead of relaying it.

Emby never gives a client the URL stored in a .strm.  The client always asks
Emby for ``/Videos/{id}/stream``, and Emby fetches the remote file with its own
HTTP client and relays the bytes, so behind a public tunnel every byte crosses
the NAS twice — out of the CDN into MediaAuto, out of MediaAuto into Emby, and
out of Emby into the tunnel.

115 binds a download link to the User-Agent that minted it, but *not* to an
address: a link minted on the NAS for the client's own agent is fetched happily
from anywhere else.  So the request can be answered with a redirect and the NAS
leaves the data path entirely.

Authorization is delegated to Emby rather than reimplemented here.  The
caller's own ticket is replayed against ``/Items/{id}/PlaybackInfo``, which
answers 401 to every credential Emby would refuse; nothing is stored on our
side and no request without a valid ticket ever reaches the drive.

Everything in this module is best-effort.  A request that cannot be turned into
a redirect with confidence is forwarded to Emby unchanged, so playback never
depends on the optimisation working.
"""

import logging
from typing import Dict, Mapping, Optional
from urllib.parse import quote

import httpx
from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from app.services import playback_proxy

logger = logging.getLogger("strm")

# Emby is on the same host and this is a control-plane call, so it must not
# inherit the long read timeout the video relay needs.
EMBY_TIMEOUT = httpx.Timeout(10.0, read=15.0)

_TOKEN_HEADERS = ("x-emby-token", "x-mediabrowser-token")
_AUTHORIZATION_HEADERS = (
    "x-emby-authorization",
    "x-mediabrowser-authorization",
    "authorization",
)
_TOKEN_QUERY = ("api_key", "apikey", "x-emby-token")

# Connection-level headers describe the hop, not the message, and copying them
# onto a different connection corrupts it.  content-encoding goes with them
# because httpx hands us a decoded body, which would no longer match either the
# encoding or the length the upstream announced.
_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "host",
})


class EmbyUnauthorized(Exception):
    """Emby refused the ticket the caller presented."""


def _emby_client() -> httpx.AsyncClient:
    # trust_env=False: an outbound HTTP proxy configured for TMDB must never
    # be used to reach a service on our own host.
    return httpx.AsyncClient(trust_env=False, timeout=EMBY_TIMEOUT)


def caller_credentials(
    headers: Mapping[str, str], query: Mapping[str, str]
) -> Dict[str, str]:
    """Collect the ticket the caller presented, in the forms Emby accepts.

    Clients place it in any of three places depending on their vintage, and
    ``query`` is expected to have lowercase keys.  An ``X-Emby-Authorization``
    without a ``Token=`` is the anonymous handshake header, not a credential.
    """
    credentials: Dict[str, str] = {}
    for name in _TOKEN_HEADERS:
        value = (headers.get(name) or "").strip()
        if value:
            credentials["X-Emby-Token"] = value
            break
    for name in _AUTHORIZATION_HEADERS:
        value = (headers.get(name) or "").strip()
        if value and "token=" in value.lower():
            credentials["X-Emby-Authorization"] = value
            break
    for name in _TOKEN_QUERY:
        value = (query.get(name) or "").strip()
        if value:
            credentials.setdefault("X-Emby-Token", value)
            break
    return credentials


async def media_source_path(
    base_url: str,
    item_id: str,
    media_source_id: str,
    credentials: Mapping[str, str],
) -> Optional[str]:
    """Return the media source's ``Path`` as Emby knows it, for this caller.

    For an item built from a .strm that path is the URL the file contains,
    which is everything needed to mint a fresh link.  Raises
    :class:`EmbyUnauthorized` when Emby rejects the ticket.
    """
    url = f"{base_url.rstrip('/')}/Items/{quote(item_id, safe='')}/PlaybackInfo"
    async with _emby_client() as client:
        response = await client.get(
            url, headers={**credentials, "Accept": "application/json"}
        )
    if response.status_code in (401, 403):
        raise EmbyUnauthorized(response.status_code)
    response.raise_for_status()
    sources = response.json().get("MediaSources") or []
    if not sources:
        return None
    if media_source_id:
        # Named but absent means the caller is asking for a version we did not
        # find; answering with a different one would play the wrong file.
        chosen = next(
            (item for item in sources if str(item.get("Id") or "") == media_source_id),
            None,
        )
        if chosen is None:
            return None
    else:
        chosen = sources[0]
    return str(chosen.get("Path") or "") or None


def _forwarded_request_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    forwarded = {
        name: value
        for name, value in headers.items()
        # accept-encoding is replaced rather than copied: a dict keyed by the
        # caller's casing would otherwise carry both and httpx would send both.
        if name.lower() not in _HOP_BY_HOP and name.lower() != "accept-encoding"
    }
    # A decoded body would no longer match the length Emby announced, and a
    # compressed video stream saves nothing anyway.
    forwarded["Accept-Encoding"] = "identity"
    return forwarded


def _forwarded_response_headers(response: httpx.Response) -> Dict[str, str]:
    forwarded = {
        name: value
        for name, value in response.headers.items()
        if name.lower() not in _HOP_BY_HOP
    }
    if "content-encoding" in response.headers:
        # httpx already decoded it, so the announced length is no longer true.
        forwarded.pop("content-length", None)
    return forwarded


async def passthrough(base_url: str, request: Request) -> Response:
    """Forward the request to Emby untouched and relay its answer back.

    This is the fallback for everything the redirect path declines, so it has
    to preserve the caller's credentials and Range headers exactly — the
    opposite of :mod:`app.services.playback_proxy`, which deliberately strips
    the caller's identity because it is talking to the CDN, not to Emby.
    """
    url = f"{base_url.rstrip('/')}{request.url.path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    upstream = await playback_proxy.open_upstream(
        request.method, url, _forwarded_request_headers(request.headers)
    )
    headers = _forwarded_response_headers(upstream.response)
    status = upstream.response.status_code
    if request.method == "HEAD":
        await upstream.aclose()
        return Response(status_code=status, headers=headers)
    return StreamingResponse(upstream.body(), status_code=status, headers=headers)

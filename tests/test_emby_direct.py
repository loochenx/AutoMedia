"""The Emby interception layer: when it redirects, and when it must not."""

import asyncio

import httpx
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request

import app.main as main
from app.services import emby_direct, playback_proxy
from app.services.pan115_guard import Pan115CircuitOpenError
from app.services.strm import build_strm_url, sign

BASE = "http://emby.invalid:8096"
STRM_BASE = "http://172.17.0.1:11580"
ITEM = "21305"


def _request(path="/emby/Videos/21305/stream", query="Static=true", headers=None):
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "client": ("10.0.0.9", 51234),
        "server": ("testserver", 80),
        "headers": Headers(headers or {}).raw,
    }
    return Request(scope)


def _emby(monkeypatch, handler):
    """Point both the PlaybackInfo call and the passthrough at ``handler``."""
    seen: list = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append({
            "method": request.method,
            "url": str(request.url),
            "headers": dict(request.headers),
        })
        return handler(request)

    def factory(*_args, **_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(record))

    monkeypatch.setattr(emby_direct, "_emby_client", factory)
    monkeypatch.setattr(playback_proxy, "_client", factory)
    return seen


def _playback_info(path, media_source_id="mediasource_21305"):
    return httpx.Response(200, json={
        "MediaSources": [{
            "Id": media_source_id, "Path": path, "Protocol": "Http",
            "IsRemote": True, "Container": "mkv",
        }]
    })


def _drive(monkeypatch, drive_id, minted, url="https://cdn.invalid/x.mkv"):
    class RecordingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            minted.append({"pickcode": pickcode, "path": path, "user_agent": user_agent})
            return url

    main.services.db_cloud_repo.add({
        "id": drive_id, "name": "Emby Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_a, **_k: RecordingDrive())


def _resolve(request):
    """Route the request the way the middleware does, regex included."""
    match = main._EMBY_STREAM_PATH.match(request.url.path)
    assert match is not None, f"the middleware would not have matched {request.url.path}"
    return asyncio.run(
        main.resolve_emby_stream(
            request, match.group("item_id"), match.group("route")
        )
    )


def _body(response):
    async def drain():
        chunks = b""
        async for chunk in response.body_iterator:
            chunks += chunk
        return chunks

    return asyncio.run(drain())


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(main.services.config, "embyBaseURL", BASE, raising=False)


def test_a_ticket_emby_accepts_becomes_a_redirect_minted_for_the_callers_agent(monkeypatch):
    strm = build_strm_url(STRM_BASE, "/影视/a.mkv", "pc-a", "drive-emby-ok")
    _emby(monkeypatch, lambda request: _playback_info(strm))
    minted: list = []
    _drive(monkeypatch, "drive-emby-ok", minted)

    response = _resolve(_request(headers={
        "user-agent": "Mozilla/5.0 Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 307
    assert response.headers["location"] == "https://cdn.invalid/x.mkv"
    # 115 binds the link to the agent that asked for it, so it has to be the
    # client's own — the whole point is that the client fetches it directly.
    assert minted == [{
        "pickcode": "pc-a", "path": "/影视/a.mkv",
        "user_agent": "Mozilla/5.0 Chrome/140",
    }]


def test_a_request_without_any_ticket_is_refused_before_a_link_is_minted(monkeypatch):
    calls = _emby(monkeypatch, lambda request: _playback_info("ignored"))
    minted: list = []
    _drive(monkeypatch, "drive-emby-anon", minted)

    response = _resolve(_request(headers={"user-agent": "Chrome/140"}))

    assert response.status_code == 401
    # This is the hole the third-party proxy on this NAS has: it redirects an
    # anonymous caller straight to the CDN. Nothing may reach 115 or Emby here.
    assert minted == []
    assert calls == []


def test_a_ticket_emby_rejects_is_rejected_here_too(monkeypatch):
    _emby(monkeypatch, lambda request: httpx.Response(401, json={}))
    minted: list = []
    _drive(monkeypatch, "drive-emby-401", minted)

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "forged",
    }))

    assert response.status_code == 401
    assert minted == []


def test_a_strm_another_tool_wrote_is_forwarded_untouched(monkeypatch):
    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return _playback_info("http://172.17.0.1:18096/play115/abc")
        return httpx.Response(206, content=b"emby-bytes",
                              headers={"content-range": "bytes 0-9/10"})

    _emby(monkeypatch, handler)
    minted: list = []
    _drive(monkeypatch, "drive-emby-foreign", minted)

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 206
    assert _body(response) == b"emby-bytes"
    assert minted == []


def test_a_tampered_signature_is_forwarded_rather_than_minted(monkeypatch):
    valid = sign("/影视/a.mkv", "pc-a", "drive-emby-sig")
    tampered = (
        f"{STRM_BASE}/redirect?path=/%E5%BD%B1%E8%A7%86/secret.mkv"
        f"&pickcode=pc-a&driveId=drive-emby-sig&sig={valid}"
    )

    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return _playback_info(tampered)
        return httpx.Response(200, content=b"emby-bytes")

    _emby(monkeypatch, handler)
    minted: list = []
    _drive(monkeypatch, "drive-emby-sig", minted)

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 200
    # Write access to the media tree must not become the right to mint a link
    # for an arbitrary file on the drive.
    assert minted == []


def test_a_caller_without_a_user_agent_keeps_the_relay(monkeypatch):
    calls = _emby(monkeypatch, lambda request: httpx.Response(
        206, content=b"emby-bytes", headers={"content-range": "bytes 0-9/10"}))
    minted: list = []
    _drive(monkeypatch, "drive-emby-noua", minted)

    response = _resolve(_request(headers={"x-emby-token": "ticket"}))

    assert response.status_code == 206
    assert _body(response) == b"emby-bytes"
    assert minted == []
    # Straight to the byte route: an agentless caller can never use a 115 link,
    # so there is nothing to ask PlaybackInfo about.
    assert [call["url"] for call in calls] == [
        f"{BASE}/emby/Videos/21305/stream?Static=true"
    ]


def test_the_url_emby_web_actually_uses_is_intercepted(monkeypatch):
    """Direct play arrives as ``original.mkv`` and carries no Static flag.

    Emby Web asks for ``/emby/videos/{id}/original.{container}`` when it means
    to play the file untouched; ``Static=true`` belongs to the ``stream``
    route.  Gating on that flag alone sent every real playback back through
    the relay, which is the whole cost this endpoint exists to avoid.
    """
    strm = build_strm_url(STRM_BASE, "/影视/九门.mkv", "pc-nine", "drive-emby-original")
    calls = _emby(monkeypatch, lambda request: _playback_info(strm))
    minted: list = []
    _drive(monkeypatch, "drive-emby-original", minted)

    response = _resolve(_request(
        path="/emby/videos/21305/original.mkv",
        query=(
            "DeviceId=a4df001e&MediaSourceId=mediasource_21305"
            "&PlaySessionId=65dcafa0&api_key=ticket"
        ),
        headers={"user-agent": "Chrome/140"},
    ))

    assert response.status_code == 307
    assert response.headers["location"] == "https://cdn.invalid/x.mkv"
    assert minted == [
        {"pickcode": "pc-nine", "path": "/影视/九门.mkv", "user_agent": "Chrome/140"}
    ]
    assert len(calls) == 1


def test_a_transcode_request_is_never_intercepted(monkeypatch):
    calls = _emby(monkeypatch, lambda request: httpx.Response(200, content=b"emby-bytes"))
    minted: list = []
    _drive(monkeypatch, "drive-emby-transcode", minted)

    response = _resolve(_request(
        query="Static=false&MediaSourceId=mediasource_21305",
        headers={"user-agent": "Chrome/140", "x-emby-token": "ticket"},
    ))

    assert response.status_code == 200
    assert minted == []
    assert len(calls) == 1


def test_the_breaker_falls_back_to_the_relay_instead_of_failing_playback(monkeypatch):
    strm = build_strm_url(STRM_BASE, "/影视/a.mkv", "pc-a", "drive-emby-breaker")

    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return _playback_info(strm)
        return httpx.Response(206, content=b"emby-bytes")

    _emby(monkeypatch, handler)

    class BreakingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            raise Pan115CircuitOpenError(retry_after=30)

    main.services.db_cloud_repo.add({
        "id": "drive-emby-breaker", "name": "Emby Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_a, **_k: BreakingDrive())

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    # Emby still has a working path to the file; a 503 here would just break
    # playback for the sake of an optimisation.
    assert response.status_code == 206
    assert _body(response) == b"emby-bytes"


def test_a_media_source_the_caller_named_but_emby_does_not_have_is_forwarded(monkeypatch):
    strm = build_strm_url(STRM_BASE, "/影视/a.mkv", "pc-a", "drive-emby-source")

    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return _playback_info(strm, media_source_id="mediasource_other")
        return httpx.Response(200, content=b"emby-bytes")

    _emby(monkeypatch, handler)
    minted: list = []
    _drive(monkeypatch, "drive-emby-source", minted)

    response = _resolve(_request(
        query="Static=true&MediaSourceId=mediasource_21305",
        headers={"user-agent": "Chrome/140", "x-emby-token": "ticket"},
    ))

    assert response.status_code == 200
    # Serving a different version than the one asked for plays the wrong file.
    assert minted == []


def test_an_unconfigured_emby_address_disables_the_endpoint(monkeypatch):
    monkeypatch.setattr(main.services.config, "embyBaseURL", "", raising=False)
    with pytest.raises(HTTPException) as raised:
        _resolve(_request(headers={"user-agent": "Chrome/140"}))
    assert raised.value.status_code == 404


def test_the_passthrough_preserves_the_callers_credentials_and_range(monkeypatch):
    calls = _emby(monkeypatch, lambda request: httpx.Response(
        206, content=b"abc",
        headers={"content-range": "bytes 0-2/9", "set-cookie": "session=x"}))

    request = _request(
        path="/emby/Videos/21305/stream.mkv",
        query="Static=true&api_key=ticket",
        headers={"range": "bytes=0-2", "x-emby-token": "ticket",
                 "accept-encoding": "gzip", "te": "trailers",
                 "upgrade": "websocket", "host": "emby.luochen.online"},
    )
    response = asyncio.run(emby_direct.passthrough(BASE, request))

    assert response.status_code == 206
    assert _body(response) == b"abc"
    assert calls[0]["url"] == f"{BASE}/emby/Videos/21305/stream.mkv?Static=true&api_key=ticket"
    assert calls[0]["headers"]["range"] == "bytes=0-2"
    assert calls[0]["headers"]["x-emby-token"] == "ticket"
    # A decoded body would no longer match the length Emby announced.
    assert calls[0]["headers"]["accept-encoding"] == "identity"
    # Hop-by-hop headers describe one connection and must not cross to another,
    # and the public hostname must not follow us to a different origin.
    assert "te" not in calls[0]["headers"]
    assert "upgrade" not in calls[0]["headers"]
    assert calls[0]["headers"]["host"] == "emby.invalid:8096"
    # Emby's own response headers are the caller's to see, cookies included:
    # this is a transparent forward, not the CDN relay.
    assert response.headers["content-range"] == "bytes 0-2/9"


def test_a_ticket_is_read_from_every_place_a_client_may_put_it():
    query_only = emby_direct.caller_credentials(Headers({}), {"api_key": "q"})
    header_only = emby_direct.caller_credentials(Headers({"x-emby-token": "h"}), {})
    authorization = emby_direct.caller_credentials(
        Headers({"x-emby-authorization": 'MediaBrowser Client="x", Token="t"'}), {}
    )
    handshake = emby_direct.caller_credentials(
        Headers({"x-emby-authorization": 'MediaBrowser Client="x", Device="y"'}), {}
    )

    assert query_only == {"X-Emby-Token": "q"}
    assert header_only == {"X-Emby-Token": "h"}
    assert authorization == {"X-Emby-Authorization": 'MediaBrowser Client="x", Token="t"'}
    # The anonymous handshake header carries no ticket, so it is not one.
    assert handshake == {}


def test_an_unreachable_emby_falls_back_to_the_relay(monkeypatch):
    def handler(request):
        if "PlaybackInfo" in str(request.url):
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, content=b"emby-bytes")

    _emby(monkeypatch, handler)
    minted: list = []
    _drive(monkeypatch, "drive-emby-down", minted)

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 200
    assert minted == []


def test_a_drive_that_cannot_mint_a_link_falls_back_to_the_relay(monkeypatch):
    strm = build_strm_url(STRM_BASE, "/影视/a.mkv", "pc-a", "drive-emby-fail")

    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return _playback_info(strm)
        return httpx.Response(200, content=b"emby-bytes")

    _emby(monkeypatch, handler)

    class FailingDrive:
        async def direct_link(self, pickcode, path, user_agent=None):
            raise RuntimeError("分享已失效")

    main.services.db_cloud_repo.add({
        "id": "drive-emby-fail", "name": "Emby Drive", "kind": "pan115",
        "is_default": False, "configs": {},
    })
    monkeypatch.setattr(main, "make_drive_client", lambda *_a, **_k: FailingDrive())

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 200
    assert _body(response) == b"emby-bytes"


def test_a_head_passthrough_closes_the_stream_without_reading_a_body(monkeypatch):
    _emby(monkeypatch, lambda request: httpx.Response(
        200, content=b"emby-bytes",
        headers={"content-length": "10", "accept-ranges": "bytes"}))

    request = _request(headers={"x-emby-token": "ticket"})
    request.scope["method"] = "HEAD"
    response = asyncio.run(emby_direct.passthrough(BASE, request))

    assert response.status_code == 200
    assert response.headers["content-length"] == "10"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.body == b""


def test_an_item_emby_reports_no_media_source_for_is_forwarded(monkeypatch):
    def handler(request):
        if "PlaybackInfo" in str(request.url):
            return httpx.Response(200, json={"MediaSources": []})
        return httpx.Response(200, content=b"emby-bytes")

    _emby(monkeypatch, handler)
    minted: list = []
    _drive(monkeypatch, "drive-emby-empty", minted)

    response = _resolve(_request(headers={
        "user-agent": "Chrome/140", "x-emby-token": "ticket",
    }))

    assert response.status_code == 200
    assert minted == []

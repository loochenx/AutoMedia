import asyncio
import gzip
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import RedirectResponse, Response

from app.services.agent_playback import AgentPlaybackConfig, AgentPlaybackService


LAN = "192.168.0.4:8097"
PUBLIC = "drivemby.fn.250410.xyz"
UPSTREAM = "http://172.17.0.1:18097"
MANAGED = "http://172.17.0.1:11580"
FILE = "/f/1900000000/agent-token/TV/a.strm"
SIGNED = MANAGED + "/redirect?path=%2FTV%2Fa.mkv&pickcode=pc&driveId=drive&sig=signed"


class BytesStream(httpx.AsyncByteStream):
    def __init__(self, content=b"body"):
        self.content = content
        self.closed = False

    async def __aiter__(self):
        yield self.content

    async def aclose(self):
        self.closed = True


def reply(status=200, content=b"body", headers=()):
    return httpx.Response(status, headers=headers, stream=BytesStream(content))


@asynccontextmanager
async def service_client(handler, resolver=None, limiter=None):
    async def default_resolver(request, path, pickcode, drive_id, signature):
        return RedirectResponse("https://cdn.invalid/video")

    config = AgentPlaybackConfig(UPSTREAM, PUBLIC, LAN, (MANAGED,))
    service = AgentPlaybackService(config, resolver=resolver or default_resolver, limiter=limiter,
                                   transport=httpx.MockTransport(handler))
    async with service.app.router.lifespan_context(service.app):
        transport = httpx.ASGITransport(app=service.app, client=("10.0.0.20", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://" + LAN,
                                    follow_redirects=False) as client:
            yield service, client


def run(coro):
    return asyncio.run(coro)


def test_agent_verifies_raw_file_entry_before_managed_resolution():
    seen = []
    resolved = []
    raw_file = "/f/1900000000/agent-token/TV/%E4%B8%AD%E6%96%87%20100%25.strm?x=%2f&x=+"

    async def resolver(request, *parameters):
        assert len(seen) == 1
        resolved.append((request.method, request.headers["user-agent"], parameters))
        return RedirectResponse("https://cdn.invalid/video")

    def handler(request):
        seen.append(request)
        return reply(302, headers={"location": SIGNED})

    async def exercise():
        async with service_client(handler, resolver) as (_, client):
            response = await client.get(raw_file, headers={"user-agent": "Rex/1"})
            assert response.status_code == 307
            assert response.headers["location"] == "https://cdn.invalid/video"

    run(exercise())
    assert seen[0].url.raw_path == raw_file.encode()
    assert str(seen[0].url).startswith(UPSTREAM + "/f/")
    assert seen[0].headers["host"] == LAN
    assert resolved == [("GET", "Rex/1", ("/TV/a.mkv", "pc", "drive", "signed"))]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_refused_agent_token_never_reaches_resolver(status):
    async def resolver(*args):
        pytest.fail("a rejected Agent request reached 115 resolution")

    async def exercise():
        async with service_client(lambda _: reply(status, b"refused"), resolver) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == status
            assert response.content == b"refused"

    run(exercise())


def test_signature_failure_is_owned_by_existing_resolver():
    async def resolver(request, path, pickcode, drive_id, signature):
        assert signature == "signed"
        raise HTTPException(403, "invalid STRM signature")

    async def exercise():
        async with service_client(lambda _: reply(302, headers={"location": SIGNED}), resolver) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == 403

    run(exercise())


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_no_user_agent_preserves_callback_streaming_compatibility(method):
    seen = []

    async def resolver(request, *parameters):
        seen.append((request.method, request.headers.get("user-agent"), request.headers.get("range")))
        return Response(b"bytes" if request.method == "GET" else b"", status_code=206,
                        headers={"content-range": "bytes 0-4/9", "content-length": "5"})

    async def exercise():
        async with service_client(lambda _: reply(302, headers={"location": SIGNED}), resolver) as (_, client):
            response = await client.request(method, FILE, headers={"user-agent": "", "range": "bytes=0-4"})
            assert response.status_code == 206
            assert "location" not in response.headers
            assert response.content == (b"bytes" if method == "GET" else b"")

    run(exercise())
    assert seen == [(method, "", "bytes=0-4")]


@pytest.mark.parametrize("location", [
    SIGNED + "&sig=duplicate",
    SIGNED + "&unexpected=yes",
    MANAGED + "/redirect?path=x&pickcode=pc",
    SIGNED + "#fragment",
    SIGNED.replace("http://", "http://user:password@"),
    SIGNED.replace("http://", "http://@"),
    SIGNED.replace(":11580", ":0"),
    MANAGED + "/redirect?path=%FF&sig=signed",
])
def test_invalid_managed_targets_are_refused_before_resolver(location):
    async def resolver(*args):
        pytest.fail("invalid redirect was resolved")

    async def exercise():
        async with service_client(lambda _: reply(302, headers={"location": location}), resolver) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == 403
            assert "location" not in response.headers

    run(exercise())


@pytest.mark.parametrize("target", ["https://foreign.invalid/file", "/foreign/file"])
def test_foreign_redirect_is_returned_without_fetching_it(target):
    calls = []

    def handler(request):
        calls.append(request)
        return reply(302, headers={"location": target})

    async def resolver(*args):
        pytest.fail("a foreign URL reached the resolver")

    async def exercise():
        async with service_client(handler, resolver) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == 302
            assert response.headers["location"] == target

    run(exercise())
    assert len(calls) == 1


def test_multiple_locations_are_not_accepted_as_a_managed_file():
    async def exercise():
        async with service_client(lambda _: reply(302, headers=[("location", SIGNED),
                                                               ("location", "https://foreign.invalid")])) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == 502
            assert "location" not in response.headers

    run(exercise())


@pytest.mark.parametrize("asynchronous", [False, True])
def test_injected_limiter_refuses_before_115_resolution(asynchronous):
    async def async_limiter(_request):
        return False

    async def resolver(*args):
        pytest.fail("limited request reached the resolver")

    async def exercise():
        limiter = async_limiter if asynchronous else lambda _: False
        async with service_client(lambda _: reply(302, headers={"location": SIGNED}), resolver,
                                  limiter) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == 429
            assert response.headers["retry-after"] == "60"

    run(exercise())


@pytest.mark.parametrize("host", ["untrusted.invalid", "drivemby.fn.250410.xyz:444", PUBLIC + ":0",
                                  "user@" + LAN, "@" + LAN])
def test_unknown_hosts_are_rejected_without_contacting_agent(host):
    def handler(_request):
        pytest.fail("unknown Host was proxied")

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.get("/", headers={"host": host})
            assert response.status_code == 421

    run(exercise())


@pytest.mark.parametrize("host", [PUBLIC, PUBLIC + ":443", LAN])
def test_known_hosts_preserve_ui_access(host):
    async def exercise():
        async with service_client(lambda _: reply()) as (_, client):
            response = await client.get("/", headers={"host": host})
            assert response.status_code == 200

    run(exercise())


@pytest.mark.parametrize(("path", "method", "status"), [
    ("/api/v1/settings", "GET", 404),
    ("/ui/api/unknown", "POST", 404),
    ("/ui/api/config", "DELETE", 405),
    (FILE, "POST", 405),
    ("/f/test//clip.strm", "GET", 400),
    ("/f/test/clip%2Fpart.strm", "GET", 400),
    ("/ui/api/update", "GET", 405),
])
def test_route_and_method_boundary(path, method, status):
    def handler(_request):
        pytest.fail("a forbidden route was proxied")

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.request(method, path)
            assert response.status_code == status

    run(exercise())


def test_ui_keeps_duplicate_cookies_without_a_shared_login_cookie_leak():
    seen = []

    def handler(request):
        seen.append(request)
        return reply(headers=[("set-cookie", "session=first; HttpOnly; Path=/"),
                              ("set-cookie", "other=second; Path=/")])

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.post("/ui/api/login", content=b'{"code":"123"}',
                                         headers={"cookie": "original=1", "origin": "https://" + PUBLIC,
                                                  "referer": "https://" + PUBLIC + "/"})
            assert len(response.headers.get_list("set-cookie")) == 2
            client.cookies.clear()
            await client.get("/ui/api/session")

    run(exercise())
    assert seen[0].headers["cookie"] == "original=1"
    assert seen[0].headers["origin"] == "https://" + PUBLIC
    assert seen[0].headers["referer"] == "https://" + PUBLIC + "/"
    assert "cookie" not in seen[1].headers


def test_untrusted_forwarding_and_connection_headers_are_removed():
    seen = []

    def handler(request):
        seen.append(request)
        return reply(headers={"connection": "x-private", "x-private": "strip", "etag": "keep"})

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.get("/ui/api/status", headers={
                "forwarded": "for=spoof", "x-forwarded-for": "spoof", "x-real-ip": "spoof",
                "x-forwarded-host": "spoof.invalid", "connection": "x-secret", "x-secret": "strip",
            })
            assert response.headers["etag"] == "keep"
            assert "connection" not in response.headers
            assert "x-private" not in response.headers

    run(exercise())
    headers = seen[0].headers
    assert "forwarded" not in headers and "x-secret" not in headers and "x-forwarded-host" not in headers
    assert headers["x-forwarded-for"] == "10.0.0.20"
    assert headers["x-real-ip"] == "10.0.0.20"
    assert headers["x-forwarded-proto"] == "http"


@pytest.mark.parametrize("body", [{"autoUpdate": True}, {"autoUpdate": 1},
                                  {"disableAutoUpdate": False},
                                  {"autoUpdate": False, "disableAutoUpdate": False},
                                  {"autoUpdate": True, "disableAutoUpdate": True}])
def test_agent_owns_auto_update_configuration(body):
    seen = []
    def handler(request):
        seen.append(request)
        return reply()

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.put("/ui/api/config", json=body)
            assert response.status_code == 200

    run(exercise())
    assert json.loads(seen[0].content) == body


def test_regular_config_save_does_not_change_agent_update_settings():
    seen = []

    def handler(request):
        seen.append(request)
        return reply()

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.put("/ui/api/config", json={"agentName": "中文 NAS"})
            assert response.status_code == 200

    run(exercise())
    assert json.loads(seen[0].content) == {"agentName": "中文 NAS"}
    assert int(seen[0].headers["content-length"]) == len(seen[0].content)


def test_explicit_disable_auto_update_is_not_changed_by_other_config_writes():
    seen = []

    def handler(request):
        seen.append(request)
        return reply()

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.put("/ui/api/config", json={"agentName": "NAS",
                                                               "disableAutoUpdate": True})
            assert response.status_code == 200

    run(exercise())
    assert json.loads(seen[0].content) == {"agentName": "NAS", "disableAutoUpdate": True}


@pytest.mark.parametrize('status', [200, 401, 409, 503])
def test_native_update_uses_agent_authentication_and_result(status):
    seen = []
    def handler(request):
        seen.append(request)
        return reply(status=status, content=b'{"result":"agent"}')
    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.post('/ui/api/update', content=b'{}', headers={'cookie': 'agent-session=fixture'})
            assert response.status_code == status
            assert response.json() == {'result': 'agent'}
    run(exercise())
    assert len(seen) == 1 and seen[0].url.path == '/ui/api/update'
    assert seen[0].method == 'POST' and seen[0].content == b'{}'
    assert seen[0].headers['cookie'] == 'agent-session=fixture'


@pytest.mark.parametrize(("body", "status"), [(b"not JSON", 400), (b"[]", 400), (b"x" * (2 << 20), 413)])
def test_ui_body_is_bounded_and_config_requires_an_object(body, status):
    async def exercise():
        async with service_client(lambda _: pytest.fail("invalid body reached Agent")) as (_, client):
            response = await client.put("/ui/api/config", content=body)
            assert response.status_code == status

    run(exercise())


def test_range_and_conditional_headers_and_status_are_preserved():
    seen = []

    def handler(request):
        seen.append(request)
        return reply(206, b"abcd", {"content-range": "bytes 1-4/10", "content-length": "4",
                                    "accept-ranges": "bytes", "etag": "v1"})

    async def exercise():
        async with service_client(handler) as (_, client):
            response = await client.get(FILE, headers={"range": "bytes=1-4", "if-range": "v1",
                                                      "if-none-match": "v0"})
            assert response.status_code == 206
            assert response.content == b"abcd"
            assert response.headers["content-range"] == "bytes 1-4/10"
            assert response.headers["content-length"] == "4"
            assert response.headers["etag"] == "v1"

    run(exercise())
    assert seen[0].headers["range"] == "bytes=1-4"
    assert seen[0].headers["if-range"] == "v1"
    assert seen[0].headers["if-none-match"] == "v0"


@pytest.mark.parametrize("status", [304, 416])
def test_conditional_or_range_refusal_keeps_agent_status(status):
    async def exercise():
        async with service_client(lambda _: reply(status, b"", {"content-range": "bytes */10"})) as (_, client):
            response = await client.get(FILE)
            assert response.status_code == status
            assert response.headers["content-range"] == "bytes */10"

    run(exercise())


def request_scope(path=FILE, method="GET"):
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": method, "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": b"", "headers": [(b"host", LAN.encode())],
            "client": ("10.0.0.20", 40000), "server": ("test", 80)}


def test_compressed_agent_body_is_streamed_without_decoding_headers_mismatch():
    compressed = gzip.compress(b"some Agent UI data")

    async def exercise():
        async with service_client(lambda _: reply(200, compressed, {
            "content-encoding": "gzip", "content-length": str(len(compressed)),
        })) as (service, _client):
            response = await service.handle(Request(request_scope()))
            result = b"".join([chunk async for chunk in response.body_iterator])
            assert result == compressed
            assert response.headers["content-encoding"] == "gzip"
            assert response.headers["content-length"] == str(len(compressed))

    run(exercise())


def test_head_does_not_read_a_body_and_releases_agent_response():
    stream = BytesStream(b"must not be sent")

    async def exercise():
        async with service_client(lambda _: httpx.Response(200, headers={"content-length": "100"},
                                                           stream=stream)) as (_, client):
            response = await client.head(FILE)
            assert response.status_code == 200
            assert response.content == b""
            assert response.headers["content-length"] == "100"
            assert stream.closed

    run(exercise())


def test_disconnect_before_stream_start_closes_upstream():
    stream = BytesStream(b"x" * 65536)

    async def exercise():
        async with service_client(lambda _: httpx.Response(200, stream=stream)) as (service, _client):
            scope = request_scope()
            response = await service.handle(Request(scope))

            async def receive():
                return {"type": "http.disconnect"}

            async def send(_message):
                raise OSError("player disconnected")

            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)
            assert stream.closed

    run(exercise())


def test_cancellation_mid_stream_releases_only_its_upstream():
    class WaitingStream(BytesStream):
        async def __aiter__(self):
            yield b"x" * 65536
            await asyncio.Event().wait()

    stream = WaitingStream()

    async def exercise():
        async with service_client(lambda _: httpx.Response(200, stream=stream)) as (service, _client):
            response = await service.handle(Request(request_scope()))
            assert await response.body_iterator.__anext__() == b"x" * 65536
            waiting = asyncio.create_task(response.body_iterator.__anext__())
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert stream.closed
            assert service.started

    run(exercise())


def test_health_and_ready_only_probe_fixed_agent_session():
    seen = []

    def handler(request):
        seen.append(request)
        return reply(200, b"{}")

    async def exercise():
        async with service_client(handler) as (service, client):
            await service.start()  # idempotent; retain the same pool
            original = service.client
            assert (await client.get("/healthz")).status_code == 200
            assert seen == []
            assert (await client.get("/readyz")).status_code == 200
            assert service.client is original
        assert not service.started

    run(exercise())
    assert len(seen) == 1
    assert str(seen[0].url) == UPSTREAM + "/ui/api/session"


@pytest.mark.parametrize(("error", "status"), [(httpx.ReadTimeout("secret URL"), 504),
                                                (httpx.ConnectError("secret URL"), 502)])
def test_agent_transport_failures_have_bounded_redacted_errors(error, status):
    def handler(_request):
        raise error

    async def exercise():
        async with service_client(handler) as (service, client):
            response = await client.get(FILE)
            assert response.status_code == status
            assert "secret" not in response.text
            assert not await service.ready()

    run(exercise())


@pytest.mark.parametrize("changes", [
    {"upstream_url": "http://user:password@upstream.invalid"},
    {"upstream_url": "http://@upstream.invalid"},
    {"upstream_url": "http://upstream.invalid:0"},
    {"upstream_url": "http://upstream.invalid/path"},
    {"public_host": "https://drivemby.invalid"},
    {"managed_redirect_origins": (MANAGED + "/redirect",)},
    {"managed_redirect_origins": ()},
])
def test_configuration_rejects_non_origin_or_credential_bearing_targets(changes):
    values = dict(upstream_url=UPSTREAM, public_host=PUBLIC, lan_authority=LAN,
                  managed_redirect_origins=(MANAGED,))
    values.update(changes)
    with pytest.raises(ValueError):
        AgentPlaybackConfig(**values)

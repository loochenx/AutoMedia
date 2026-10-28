"""A fixed Agent entry point that resolves managed STRMs inside MediaAuto.

The Agent remains the authority for its expiring ``/f`` tokens.  Only a 302
from that fixed Agent can select a managed STRM; the injected resolver remains
the authority for MediaAuto's separate STRM signature and 115 behaviour.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
import json
from urllib.parse import parse_qsl, urlsplit

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app.services.emby_adapter import EmbyAdapter


Resolver = Callable[[Request, str, str, str | None, str], Awaitable[Response]]
Limiter = Callable[[Request], bool | Awaitable[bool]]
_CHUNK_SIZE = 1 << 16
_MAX_UI_BODY = 1 << 20
_HOP_HEADERS = frozenset({
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"te", b"trailer", b"transfer-encoding", b"upgrade",
})
_UI_METHODS = {
    "/": frozenset({"GET", "HEAD"}),
    "/ui/logo.png": frozenset({"GET", "HEAD"}),
    "/ui/app.css": frozenset({"GET", "HEAD"}),
    "/ui/app.js": frozenset({"GET", "HEAD"}),
    "/ui/api/session": frozenset({"GET"}),
    "/ui/api/status": frozenset({"GET"}),
    "/ui/api/config": frozenset({"GET", "PUT"}),
    "/ui/api/browse": frozenset({"GET"}),
    "/ui/api/logs": frozenset({"GET"}),
    "/ui/api/login": frozenset({"POST"}),
    "/ui/api/logout": frozenset({"POST"}),
    "/ui/api/checks": frozenset({"POST"}),
    "/ui/api/sync": frozenset({"POST"}),
    "/ui/api/sources/test": frozenset({"POST"}),
}
_HEALTH_PATHS = frozenset({"/healthz", "/readyz", "/__mediaauto_agent_healthz"})
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"]
_MANAGED_UPDATE_MESSAGE = (
    "Agent 内置更新已停用，请到 MediaAuto「管理 → 系统更新」管理官方 Docker 镜像更新。"
)


def _managed_update_response() -> JSONResponse:
    # The official Agent UI displays `error`; keep `detail` for existing callers.
    return JSONResponse({"error": _MANAGED_UPDATE_MESSAGE, "detail": _MANAGED_UPDATE_MESSAGE}, status_code=409)


def _authority(value: str, *, default_port: int | None = None) -> tuple[str, int | None]:
    """Parse an authority, rejecting URL components and ambiguous Host values."""
    if not isinstance(value, str) or not value or any(ord(c) <= 32 for c in value):
        raise ValueError("invalid_agent_authority")
    parts = urlsplit("//" + value)
    if (not parts.hostname or parts.username is not None or parts.password is not None or parts.path
        or parts.query or parts.fragment or "\\" in value or "," in value
        or value.endswith(":") or parts.port == 0):
        raise ValueError("invalid_agent_authority")
    return parts.hostname.lower(), parts.port or default_port


def _origin(value: str) -> tuple[str, str, int]:
    if not isinstance(value, str) or any(ord(c) <= 32 for c in value) or "\\" in value:
        raise ValueError("invalid_agent_origin")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname
        or parts.username is not None or parts.password is not None or parts.port == 0):
        raise ValueError("invalid_agent_origin")
    return parts.scheme, parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)


@dataclass(frozen=True)
class AgentPlaybackConfig:
    upstream_url: str
    public_host: str
    lan_authority: str
    managed_redirect_origins: tuple[str, ...]

    def __post_init__(self) -> None:
        _origin(self.upstream_url)
        parts = urlsplit(self.upstream_url)
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("invalid_agent_upstream")
        _authority(self.public_host, default_port=443)
        _authority(self.lan_authority)
        if not self.managed_redirect_origins:
            raise ValueError("managed_agent_origins_required")
        for value in self.managed_redirect_origins:
            _origin(value)
            parts = urlsplit(value)
            if parts.path not in ("", "/") or parts.query or parts.fragment:
                raise ValueError("invalid_managed_agent_origin")


def _connection_headers(headers: list[tuple[bytes, bytes]]) -> set[bytes]:
    result = set(_HOP_HEADERS)
    for name, value in headers:
        if name.lower() == b"connection":
            result.update(item.strip().lower() for item in value.split(b",") if item.strip())
    return result


def _response_headers(response: httpx.Response) -> list[tuple[bytes, bytes]]:
    blocked = _connection_headers(response.headers.raw)
    return [(name.lower(), value) for name, value in response.headers.raw
            if name.lower() not in blocked]


class _AgentBody:
    def __init__(self, response: httpx.Response):
        self.response = response
        self.closed = False

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        # Disconnect cancellation must not prevent returning a connection to
        # the shared pool.  This closes only this response, not the pool.
        with anyio.CancelScope(shield=True):
            await self.response.aclose()

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self.response.aiter_raw(_CHUNK_SIZE):
                yield chunk
        finally:
            await self.close()


class _AgentStreamingResponse(StreamingResponse):
    def __init__(self, upstream: httpx.Response):
        self.upstream_body = _AgentBody(upstream)
        super().__init__(self.upstream_body.chunks(), status_code=upstream.status_code)
        self.raw_headers = _response_headers(upstream)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A player may disconnect before the iterator gets its first turn.
            await self.upstream_body.close()


class AgentPlaybackService:
    def __init__(
        self, config: AgentPlaybackConfig, *, resolver: Resolver,
        limiter: Limiter | None = None, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.resolver = resolver
        self.limiter = limiter
        self.transport = transport
        self.emby = EmbyAdapter(config.lan_authority, config.public_host, config.upstream_url,
                                agent_transport=transport)
        self.client: httpx.AsyncClient | None = None
        self._managed_origins = {_origin(value) for value in config.managed_redirect_origins}
        self._public_authority = _authority(config.public_host, default_port=443)
        self._lan_authority = _authority(config.lan_authority)

        @asynccontextmanager
        async def lifespan(_app: Starlette):
            await self.start()
            try:
                yield
            finally:
                await self.close()

        self.app = Starlette(
            routes=[Route("/{path:path}", self.handle, methods=_METHODS)], lifespan=lifespan,
        )
        self.app.state.agent_playback = self

    async def start(self) -> None:
        if self.client is not None and not self.client.is_closed:
            return
        self.client = httpx.AsyncClient(
            transport=self.transport, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(30.0, connect=3.0, pool=3.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
        )

    async def close(self) -> None:
        await self.emby.close()
        client, self.client = self.client, None
        if client is not None:
            await client.aclose()

    @property
    def started(self) -> bool:
        return self.client is not None and not self.client.is_closed

    def _url(self, raw_path: bytes, query: bytes = b"") -> httpx.URL:
        # copy_with(raw_path=...) preserves percent-encoding and the order and
        # multiplicity of query arguments; URL joins would reinterpret them.
        target = raw_path + (b"?" + query if query else b"")
        return httpx.URL(self.config.upstream_url).copy_with(raw_path=target)

    async def ready(self) -> bool:
        client = self.client
        if client is None or client.is_closed:
            return False
        try:
            probe = httpx.Request("GET", self._url(b"/ui/api/session"),
                                  headers={"Host": self.config.lan_authority})
            response = await client.send(probe, stream=True)
            try:
                return response.status_code == 200
            finally:
                await response.aclose()
        except httpx.HTTPError:
            return False

    def _valid_host(self, request: Request) -> bool:
        hosts = [value for name, value in request.headers.raw if name.lower() == b"host"]
        if len(hosts) != 1:
            return False
        try:
            host = hosts[0].decode("ascii")
            parsed = _authority(host)
            if parsed == self._lan_authority:
                return True
            if _authority(host, default_port=443) == self._public_authority:
                return True
            return (request.url.path in _HEALTH_PATHS
                    and parsed[0] in {"127.0.0.1", "::1", "localhost"})
        except (ValueError, UnicodeError):
            return False

    def _request_headers(self, request: Request, *, json_body: bool = False) -> list[tuple[bytes, bytes]]:
        blocked = _connection_headers(request.headers.raw) | {b"content-length", b"forwarded", b"x-real-ip"}
        headers = [(name, value) for name, value in request.headers.raw
                   if name.lower() not in blocked and not name.lower().startswith(b"x-forwarded-")
                   and (not json_body or name.lower() != b"content-type")]
        if json_body:
            headers.append((b"content-type", b"application/json"))
        peer = request.client.host if request.client else "unknown"
        headers.extend([
            (b"x-real-ip", peer.encode("ascii", "replace")),
            (b"x-forwarded-for", peer.encode("ascii", "replace")),
            (b"x-forwarded-proto", request.url.scheme.encode("ascii")),
        ])
        return headers

    async def _body(self, request: Request) -> bytes:
        result = bytearray()
        async for chunk in request.stream():
            if len(result) + len(chunk) > _MAX_UI_BODY:
                raise _BodyTooLarge
            result.extend(chunk)
        return bytes(result)

    def _managed_parameters(self, location: str) -> tuple[str, str, str | None, str] | None:
        if any(ord(c) <= 32 for c in location) or "\\" in location:
            raise ValueError("invalid_agent_redirect")
        parts = urlsplit(location)
        if parts.port == 0:
            raise ValueError("invalid_agent_redirect")
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            # A relative redirect is legitimate for foreign Agent files and
            # is passed through without ever being fetched by this service.
            return None
        origin = (parts.scheme, parts.hostname.lower(),
                  parts.port or (443 if parts.scheme == "https" else 80))
        if origin not in self._managed_origins:
            return None
        if parts.path != "/redirect":
            return None
        if parts.fragment or parts.username is not None or parts.password is not None:
            raise ValueError("invalid_managed_redirect")
        items = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True,
                          encoding="utf-8", errors="strict", max_num_fields=8)
        values = dict(items)
        if (len(items) != len(values) or set(values) - {"path", "pickcode", "driveId", "sig"}
            or not values.get("path") or not values.get("sig")
            or any(any(ord(c) < 32 for c in value) for value in values.values())):
            raise ValueError("invalid_managed_redirect")
        return values["path"], values.get("pickcode", ""), values.get("driveId"), values["sig"]

    async def handle(self, request: Request) -> Response:
        if not self._valid_host(request):
            return JSONResponse({"detail": "播放入口地址不受支持"}, status_code=421)
        path = request.url.path
        method = request.method
        if path.startswith("/emby/"):
            if not self.started:
                return JSONResponse({"detail": "播放服务尚未就绪"}, status_code=503)
            host = request.headers["host"]
            public = _authority(host, default_port=443) == self._public_authority
            return await self.emby.handle(request, public=public)
        if path in _HEALTH_PATHS:
            if method not in {"GET", "HEAD"}:
                return Response(status_code=405, headers={"Allow": "GET, HEAD"})
            ok = await self.ready() if path == "/readyz" else self.started
            response = JSONResponse({"ready": ok}, status_code=200 if ok else 503)
            if method == "HEAD":
                response.body = b""
            return response
        if path == "/ui/api/update":
            if method != "POST":
                return Response(status_code=405, headers={"Allow": "POST"})
            return _managed_update_response()
        file_entry = path.startswith("/f/")
        methods = frozenset({"GET", "HEAD"}) if file_entry else _UI_METHODS.get(path)
        if methods is None:
            return Response(status_code=404)
        if method not in methods:
            return Response(status_code=405, headers={"Allow": ", ".join(sorted(methods))})
        client = self.client
        if client is None or client.is_closed:
            return JSONResponse({"detail": "Agent 播放服务尚未就绪"}, status_code=503)
        body = b""
        config_write = path == "/ui/api/config" and method == "PUT"
        if method in {"POST", "PUT"}:
            try:
                body = await self._body(request)
            except _BodyTooLarge:
                return JSONResponse({"detail": "请求内容过大"}, status_code=413)
        if config_write:
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError):
                return JSONResponse({"detail": "Agent 配置必须是 JSON 对象"}, status_code=400)
            if not isinstance(data, dict):
                return JSONResponse({"detail": "Agent 配置必须是 JSON 对象"}, status_code=400)
            if (data.get("autoUpdate", False) is not False
                or data.get("disableAutoUpdate", True) is not True):
                return _managed_update_response()
            data["autoUpdate"] = False
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw_path = request.scope.get("raw_path", path.encode("utf-8"))
        # ASGI raw_path does not contain query_string. Never accept a target
        # authority or a control character through the incoming request path.
        if not raw_path.startswith(b"/") or any(c < 32 for c in raw_path) or b"\\" in raw_path:
            return Response(status_code=400)
        upstream_request = httpx.Request(
            method, self._url(raw_path, request.scope.get("query_string", b"")),
            headers=self._request_headers(request, json_body=config_write), content=body,
        )
        try:
            upstream = await client.send(upstream_request, stream=True)
        except httpx.TimeoutException:
            return JSONResponse({"detail": "Agent 访问超时"}, status_code=504)
        except httpx.HTTPError:
            return JSONResponse({"detail": "Agent 暂不可用"}, status_code=502)
        try:
            if file_entry and upstream.status_code == 302:
                locations = upstream.headers.get_list("location")
                if len(locations) != 1:
                    await upstream.aclose()
                    return JSONResponse({"detail": "Agent 文件跳转无效"}, status_code=502)
                try:
                    parameters = self._managed_parameters(locations[0])
                except (ValueError, UnicodeError):
                    await upstream.aclose()
                    return JSONResponse({"detail": "受管 STRM 播放地址无效"}, status_code=403)
                if parameters is not None:
                    await upstream.aclose()
                    if self.limiter is not None:
                        allowed = self.limiter(request)
                        if inspect.isawaitable(allowed):
                            allowed = await allowed
                        if not allowed:
                            return JSONResponse({"detail": "播放请求过于频繁，请稍后重试"},
                                                status_code=429, headers={"Retry-After": "60"})
                    # The original request carries the actual player's UA,
                    # method and Range. The callback also verifies the STRM
                    # signature before drive lookup or any 115 operation.
                    return await self.resolver(request, *parameters)
            if method == "HEAD":
                head_response = Response(status_code=upstream.status_code)
                head_response.raw_headers = _response_headers(upstream)
                await upstream.aclose()
                return head_response
            return _AgentStreamingResponse(upstream)
        except BaseException:
            await _AgentBody(upstream).close()
            raise


class _BodyTooLarge(Exception):
    pass


def create_agent_playback_app(
    config: AgentPlaybackConfig, *, resolver: Resolver, limiter: Limiter | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    return AgentPlaybackService(config, resolver=resolver, limiter=limiter, transport=transport).app

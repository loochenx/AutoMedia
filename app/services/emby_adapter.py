"""Stateless Emby control-plane adapter; media bytes keep using the Agent entry.

Only a positive, private-Agent proof may collapse two NAS access lines. Library
lists never fan out into per-item cloud requests. No proof preserves the sources.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlsplit

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.config import AppConfig
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader


UPSTREAM = "https://drivemby.com/emby"
MAX_BODY = 1024 * 1024
MAX_JSON = 16 * 1024 * 1024
_ID = r"[A-Za-z0-9_-]{1,200}"
_ROUTES = (
    (r"/System/(?:Info(?:/Public)?|Ext/ServerDomains)", "GET"),
    (r"/System/Ping", "GET POST"),
    (r"/Users/Public", "GET"),
    (r"/Users/AuthenticateByName", "POST"),
    (r"/Sessions/Logout", "POST"),
    (r"/Sessions/Playing(?:/(?:Progress|Stopped|Ping))?", "POST"),
    (rf"/Users/{_ID}", "GET"),
    (rf"/Users/{_ID}/(?:Views|Watchlist|PlaybackHistory)", "GET"),
    (rf"/Users/{_ID}/PlaybackHistory/{_ID}", "DELETE"),
    (rf"/Users/{_ID}/PlaybackHistory/Clear", "POST"),
    (rf"/Users/{_ID}/(?:FavoriteItems|PlayedItems|WatchlistItems)/{_ID}", "POST DELETE"),
    (rf"/Users/{_ID}/Items(?:/{_ID})?", "GET"),
    (rf"/Users/{_ID}/Items/{_ID}/HideFromResume", "POST"),
    (r"/(?:Items|Items/Counts|Genres|Studios|Shows/NextUp)", "GET"),
    (rf"/Shows/{_ID}/(?:Seasons|Episodes)", "GET"),
    (rf"/Items/{_ID}/PlaybackInfo", "GET POST"),
    (rf"/Items/{_ID}/Similar", "GET"),
    (rf"/Videos/{_ID}/AdditionalParts", "GET"),
    (rf"/(?:Items|Users)/{_ID}/Images/[A-Za-z]+(?:/[0-9]+)?", "GET HEAD"),
    (rf"/Videos/{_ID}/stream(?:\.[A-Za-z0-9]+)?", "GET HEAD"),
    (rf"/Items/{_ID}/Download", "GET HEAD"),
    # Emby text subtitle endpoints used by Rex; these never proxy arbitrary URLs.
    (rf"/Videos/{_ID}/{_ID}/Subtitles/[0-9]+(?:/[0-9]+)?/Stream\.[A-Za-z0-9]+", "GET HEAD"),
)
ROUTES = tuple((re.compile(pattern + r"\Z", re.I), frozenset(methods.split()))
               for pattern, methods in _ROUTES)
_REQUEST_HEADERS = frozenset({
    "accept", "accept-language", "user-agent", "content-type", "range", "if-range",
    "x-emby-token", "x-emby-authorization", "x-mediabrowser-token", "authorization",
    "x-emby-client", "x-emby-device-name", "x-emby-device-id", "x-emby-client-version",
})
_AUTH_HEADERS = frozenset({"x-emby-token", "x-emby-authorization", "x-mediabrowser-token", "authorization"})
_REPLY_HEADERS = frozenset({
    "content-type", "content-length", "content-range", "content-encoding", "accept-ranges",
    "etag", "last-modified", "location", "retry-after", "www-authenticate",
})
ReadStrm = Callable[[str], Awaitable[bytes]]


class _UpstreamStream(StreamingResponse):
    def __init__(self, upstream: httpx.Response, headers: dict[str, str]):
        self.upstream = upstream
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code, headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()


async def read_local_strm(ref: str) -> bytes:
    def read() -> bytes:
        with RootReader(Path(AppConfig.load().localMediaRoot)) as reader:
            raw = reader.read(ref, 65536).data
            if not reader.unchanged():
                raise CatalogReadError("root_changed")
            return raw

    return await anyio.to_thread.run_sync(read)


def source_ref(source: dict) -> str | None:
    origin = source.get("Origin")
    if not isinstance(origin, dict) or str(origin.get("Drive", "")).lower() != "nas":
        return None
    name, directory = origin.get("FileName"), origin.get("Directory")
    if (not isinstance(name, str) or not name.lower().endswith(".strm") or "/" in name
            or not isinstance(directory, str)):
        return None
    ref = (directory.strip("/") + "/" + name).lstrip("/")
    if (not ref or "\\" in ref or any(ord(c) < 32 or ord(c) == 127 for c in ref)
            or any(part in {"", ".", ".."} for part in ref.split("/"))):
        return None
    return ref


def candidate_pair(sources: list) -> tuple[dict, dict] | None:
    if len(sources) != 2 or any(not isinstance(s, dict) for s in sources):
        return None
    by_line = {}
    for source in sources:
        ref = source_ref(source)
        if ref is None or not isinstance(source.get("Id"), str) or not re.fullmatch(_ID, source["Id"]):
            return None
        for label in ("局域网", "外网"):
            if source.get("Name") == label + " · " + source["Origin"]["FileName"]:
                if label in by_line:
                    return None
                by_line[label] = source
    if set(by_line) != {"局域网", "外网"}:
        return None
    lan, wan = by_line["局域网"], by_line["外网"]
    if lan["Id"] == wan["Id"] or source_ref(lan) != source_ref(wan):
        return None
    # Stream metadata, account extensions and all other identity facts must agree.
    def identity(source: dict) -> dict:
        result = {k: v for k, v in source.items() if k not in {"Id", "Name", "Path", "DirectStreamUrl", "MediaStreams"}}
        if "MediaStreams" in source:
            streams = source["MediaStreams"]
            if isinstance(streams, list):
                result["MediaStreams"] = [
                    {k: v for k, v in stream.items() if k not in {"Path", "DeliveryUrl"}}
                    if isinstance(stream, dict) else stream for stream in streams
                ]
            else:
                result["MediaStreams"] = streams
        return result

    if identity(lan) != identity(wan):
        return None
    return lan, wan


@dataclass(frozen=True)
class LineProof:
    canonical_id: str
    ids: frozenset[str]
    ref: str
    expires: float


class EmbyAdapter:
    def __init__(self, lan_authority: str, public_host: str, agent_url: str, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 agent_transport: httpx.AsyncBaseTransport | None = None,
                 read_strm: ReadStrm = read_local_strm):
        self.lan_origin = "http://" + lan_authority
        self.public_origin = "https://" + public_host
        self.origins = {self.lan_origin, self.public_origin}
        self.agent_url = agent_url
        self.transport, self.agent_transport, self.read_strm = transport, agent_transport, read_strm
        self.client: httpx.AsyncClient | None = None
        self.agent: httpx.AsyncClient | None = None
        self.proofs: OrderedDict[tuple[str, str, str], LineProof] = OrderedDict()
        self.budgets: OrderedDict[tuple[str, bool], tuple[float, int]] = OrderedDict()
        self.proof_slots = asyncio.Semaphore(4)

    def start(self) -> None:
        if self.client is None:
            self.client = httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                                           timeout=httpx.Timeout(20, connect=4, pool=4),
                                           limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
            self.agent = httpx.AsyncClient(transport=self.agent_transport, trust_env=False, follow_redirects=False,
                                          timeout=4, limits=httpx.Limits(max_connections=8))

    async def close(self) -> None:
        for client in (self.client, self.agent):
            if client is not None:
                await client.aclose()
        self.client = self.agent = None
        self.proofs.clear()
        self.budgets.clear()

    def admit(self, peer: str, login: bool) -> bool:
        now = time.monotonic()
        key = (peer, login)
        window, maximum = (600, 12) if login else (60, 1200)
        start, count = self.budgets.get(key, (now, 0))
        if now - start >= window:
            start, count = now, 0
        self.budgets[key] = (start, count + 1)
        self.budgets.move_to_end(key)
        while len(self.budgets) > 4096:
            self.budgets.popitem(last=False)
        return count < maximum

    def cached(self, owner: str, item: str, source: str) -> LineProof | None:
        key = (owner, item, source)
        proof = self.proofs.get(key)
        if proof is not None and proof.expires > time.monotonic():
            self.proofs.move_to_end(key)
            return proof
        self.proofs.pop(key, None)
        return None

    def signed_path(self, source: dict, ref: str) -> str | None:
        value = source.get("Path") or source.get("DirectStreamUrl")
        if not isinstance(value, str) or any(ord(c) < 32 for c in value) or "\\" in value:
            return None
        try:
            p = urlsplit(value)
            origin = f"{p.scheme}://{p.netloc}"
            segments = unquote(p.path, errors="strict").split("/", 4)
            if (origin not in self.origins or p.username or p.password or p.query or p.fragment
                    or len(segments) != 5 or segments[:2] != ["", "f"]
                    or not segments[2].isdigit() or not re.fullmatch(r"[A-Za-z0-9_-]+", segments[3])
                    or segments[4] != ref):
                return None
            return p.path
        except (ValueError, UnicodeError):
            return None

    def agent_location(self, value: str, origin: str) -> str:
        """Adapt signed artwork/subtitle addresses, never arbitrary redirects."""
        try:
            p = urlsplit(value)
            segments = unquote(p.path, errors="strict").split("/", 4)
            if (len(segments) == 5 and segments[:2] == ["", "f"]
                    and self.signed_path({"Path": value}, segments[4]) is not None
                    and all(part not in {"", ".", ".."} for part in segments[4].split("/"))
                    and "\\" not in segments[4] and not any(ord(c) < 32 for c in segments[4])):
                return origin + p.path
        except (ValueError, UnicodeError):
            pass
        return value

    async def redirect_location(self, value: str, origin: str) -> str:
        changed = self.agent_location(value, origin)
        if changed == value:
            return value
        # A different NAS may use the same private IP. Verify this signed entry
        # with our Agent before adapting even an artwork redirect.
        try:
            assert self.agent is not None
            parts = urlsplit(value)
            response = await self.agent.head(self.agent_url + parts.path, headers={"Host": parts.netloc})
            return changed if response.status_code in {200, 206, 302} else value
        except httpx.HTTPError:
            return value

    async def json_request(self, path: str, query: bytes, headers: list[tuple[str, str]]) -> dict:
        assert self.client is not None
        url = httpx.URL(UPSTREAM + path).copy_with(query=query)
        response = await self.client.send(httpx.Request("GET", url, headers=headers), stream=True)
        self.client.cookies.clear()
        try:
            raw = await self.read_json_bytes(response)
            if response.status_code != 200:
                raise ValueError("proof_cloud_refused")
        finally:
            with anyio.CancelScope(shield=True):
                await response.aclose()
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("proof_response_invalid")
        return value

    @staticmethod
    async def read_json_bytes(response: httpx.Response) -> bytes:
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > MAX_JSON:
                raise ValueError("upstream_json_too_large")
            raw.extend(chunk)
        return bytes(raw)

    async def prove(self, owner: str, item: str, pair: tuple[dict, dict],
                    query: bytes, headers: list[tuple[str, str]]) -> LineProof | None:
        lan, wan = pair
        cached = self.cached(owner, item, lan["Id"])
        ref = source_ref(lan)
        if cached and ref == cached.ref and cached.ids == frozenset((lan["Id"], wan["Id"])):
            return cached
        assert ref is not None
        async with asyncio.timeout(8), self.proof_slots:
            try:
                before = await self.read_strm(ref)
                entries = []
                for source in pair:
                    if source.get("Path") or source.get("DirectStreamUrl"):
                        entries.append(source)
                    else:
                        params = httpx.QueryParams(query.decode("ascii")).remove("MediaSourceId")
                        params = params.set("MediaSourceId", source["Id"])
                        data = await self.json_request(f"/Items/{item}/PlaybackInfo", str(params).encode(), headers)
                        candidates = data.get("MediaSources", [])
                        found = [s for s in candidates if isinstance(s, dict) and s.get("Id") == source["Id"]]
                        if len(found) != 1:
                            return None
                        entries.append(found[0])
                paths = [self.signed_path(s, ref) for s in entries]
                if any(path is None for path in paths):
                    return None
                assert self.agent is not None
                target = before.decode("utf-8-sig").strip()
                if len(target.splitlines()) != 1 or not target.startswith(("http://", "https://")):
                    return None
                # Both original signed entries must belong to this exact Agent
                # and redirect to this exact local STRM. Never follow to 115.
                for source, path in zip(entries, paths, strict=True):
                    original = urlsplit(source.get("Path") or source["DirectStreamUrl"])
                    response = await self.agent.head(self.agent_url + str(path), headers={"Host": original.netloc})
                    if response.status_code != 302 or response.headers.get_list("location") != [target]:
                        return None
                if before != await self.read_strm(ref):
                    return None
                proof = LineProof(lan["Id"], frozenset((lan["Id"], wan["Id"])), ref, time.monotonic() + 120)
                for source_id in proof.ids:
                    self.proofs[(owner, item, source_id)] = proof
                while len(self.proofs) > 2048:
                    self.proofs.popitem(last=False)
                return proof
            except (OSError, CatalogReadError, httpx.HTTPError, ValueError, UnicodeError, KeyError):
                return None

    async def project(self, value: object, owner: str, item: str, origin: str, *,
                      acquire: bool, query: bytes, headers: list[tuple[str, str]]) -> None:
        if isinstance(value, list):
            for child in value:
                await self.project(child, owner, "", origin, acquire=False, query=query, headers=headers)
            return
        if not isinstance(value, dict):
            return
        item = str(value.get("Id") or item)
        sources = value.get("MediaSources")
        if isinstance(sources, list) and re.fullmatch(_ID, item):
            # Never merge separate files or more than two ambiguous routes.
            groups: dict[str, list] = {}
            for source in sources:
                if isinstance(source, dict) and (ref := source_ref(source)):
                    groups.setdefault(ref, []).append(source)
            remove: set[str] = set()
            for group in groups.values():
                pair = candidate_pair(group)
                if pair:
                    proof = self.cached(owner, item, pair[0]["Id"])
                    if acquire:
                        try:
                            proof = await self.prove(owner, item, pair, query, headers)
                        except TimeoutError:
                            proof = None
                    if (proof and proof.ref == source_ref(pair[0])
                            and proof.ids == frozenset((pair[0]["Id"], pair[1]["Id"]))):
                        remove.add(pair[1]["Id"])
            kept = []
            for source in sources:
                if not isinstance(source, dict) or source.get("Id") in remove:
                    if not isinstance(source, dict):
                        kept.append(source)
                    continue
                proof = self.cached(owner, item, str(source.get("Id", "")))
                if proof and source_ref(source) == proof.ref:
                    source["Name"] = proof.ref.rsplit("/", 1)[-1]
                    for field in ("Path", "DirectStreamUrl"):
                        if field in source and (path := self.signed_path({"Path": source[field]}, proof.ref)):
                            source[field] = origin + path
                    streams = source.get("MediaStreams")
                    for stream in streams if isinstance(streams, list) else []:
                        if isinstance(stream, dict) and stream.get("IsExternal"):
                            for field in ("Path", "DeliveryUrl"):
                                if isinstance(stream.get(field), str):
                                    stream[field] = self.agent_location(stream[field], origin)
                kept.append(source)
            value["MediaSources"] = kept
            if "MediaSourceCount" in value:
                value["MediaSourceCount"] = len(kept)
        for key, child in value.items():
            if key != "MediaSources" and isinstance(child, (dict, list)):
                await self.project(child, owner, "", origin, acquire=False, query=query, headers=headers)

    async def handle(self, request: Request, *, public: bool) -> Response:
        path = request.url.path[len("/emby"):]
        allowed = set().union(*(methods for pattern, methods in ROUTES if pattern.fullmatch(path)))
        if not allowed:
            return Response(status_code=404)
        if request.method not in allowed:
            return Response(status_code=405, headers={"Allow": ", ".join(sorted(allowed))})
        peer = request.client.host if request.client else "unknown"
        if not self.admit(peer, path.lower() == "/users/authenticatebyname"):
            return Response(status_code=429, headers={"Retry-After": "60"})
        raw_path = request.scope.get("raw_path", b"")
        if (not raw_path.startswith(b"/emby/") or b"%" in raw_path
                or any(c < 32 for c in raw_path) or b"\\" in raw_path):
            return Response(status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                return Response(status_code=413)
            body.extend(chunk)
        headers = [(k, v) for k, v in request.headers.items() if k.lower() in _REQUEST_HEADERS]
        headers.append(("accept-encoding", "identity"))
        query = request.scope.get("query_string", b"")
        auth = [(k.lower(), v) for k, v in headers if k.lower() in _AUTH_HEADERS]
        auth.extend((k.lower(), v) for k, v in request.query_params.multi_items()
                    if k.lower() in {"api_key", "x-emby-token", "token"})
        owner = hashlib.sha256(json.dumps(sorted(auth)).encode()).hexdigest()
        self.start()
        assert self.client is not None
        upstream: httpx.Response | None = None
        try:
            url = httpx.URL(UPSTREAM + path).copy_with(query=query)
            # Construct explicitly: shared connection pools never share cookies.
            upstream = await self.client.send(httpx.Request(request.method, url, headers=headers, content=bytes(body)), stream=True)
            self.client.cookies.clear()
            reply_headers = {k: v for k, v in upstream.headers.items() if k.lower() in _REPLY_HEADERS}
            if request.method == "HEAD":
                return Response(status_code=upstream.status_code, headers=reply_headers)
            if upstream.status_code in {204, 304}:
                return Response(status_code=upstream.status_code, headers=reply_headers)
            if "application/json" in upstream.headers.get("content-type", ""):
                raw = await self.read_json_bytes(upstream)
                value = json.loads(raw)
                origin = self.public_origin if public else self.lan_origin
                detail = re.fullmatch(rf"/Users/{_ID}/Items/({_ID})", path, re.I)
                playback = re.fullmatch(rf"/Items/({_ID})/PlaybackInfo", path, re.I)
                match = detail or playback
                item = match.group(1) if match is not None else ""
                if upstream.status_code == 200:
                    proof_query = query
                    if playback and body:
                        supplied = json.loads(body)
                        if isinstance(supplied, dict):
                            params = httpx.QueryParams(query.decode("ascii"))
                            for key in ("UserId", "PlaybackUserAgent"):
                                if key in supplied and key not in params:
                                    params = params.set(key, str(supplied[key]))
                            proof_query = str(params).encode()
                    if playback and isinstance(value, dict):
                        sources = value.get("MediaSources")
                        if (isinstance(sources, list) and len(sources) == 1 and isinstance(sources[0], dict)
                                and source_ref(sources[0]) and not self.cached(owner, item, str(sources[0].get("Id", "")))):
                            params = httpx.QueryParams(proof_query.decode("ascii")).remove("MediaSourceId")
                            try:
                                expanded = await self.json_request(path, str(params).encode(), headers)
                                await self.project(expanded, owner, item, origin, acquire=True, query=proof_query, headers=headers)
                            except (httpx.HTTPError, ValueError, UnicodeError):
                                pass  # Optional identity proof cannot hide a valid original source.
                    await self.project(value, owner, item, origin, acquire=bool(detail or playback), query=proof_query, headers=headers)
                    if path.lower() == "/system/ext/serverdomains" and isinstance(value, dict):
                        value["data"] = [{"name": "局域网", "url": self.lan_origin + "/emby"},
                                         {"name": "外网", "url": self.public_origin + "/emby"}]
                for key in ("content-length", "content-encoding", "etag", "last-modified"):
                    reply_headers.pop(key, None)
                reply_headers["cache-control"] = "no-store"
                return JSONResponse(value, status_code=upstream.status_code, headers=reply_headers)
            if "location" in reply_headers and reply_headers["location"].startswith(("/emby/", "/Items/", "/Videos/")):
                location = reply_headers["location"]
                reply_headers["location"] = (self.public_origin if public else self.lan_origin) + ("" if location.startswith("/emby/") else "/emby") + location
            if "location" in reply_headers:
                reply_headers["location"] = await self.redirect_location(reply_headers["location"], self.public_origin if public else self.lan_origin)
            owned, upstream = upstream, None
            return _UpstreamStream(owned, reply_headers)
        except httpx.TimeoutException:
            return JSONResponse({"error": {"code": "drivemby_timeout"}}, status_code=504)
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TypeError):
            return JSONResponse({"error": {"code": "drivemby_unavailable"}}, status_code=502)
        finally:
            if upstream is not None:
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()

"""One explicitly enabled HTTPS enclosure read, never a general URL fetcher."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

import h11
import httpx

from app.contracts.torrent_manifest import MAX_TORRENT_BYTES


_AUTHORITY = re.compile(r"(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?::443)?")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_PATH = re.compile(r"(?:/[A-Za-z0-9_-][A-Za-z0-9._~\-]{0,127})+/?")
_QUERY = re.compile(r"(?:[A-Za-z0-9_~!$&'()*+,;=:@/?\.\-]|%[0-9A-Fa-f]{2})+")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_MIME = b"application/x-bittorrent"
_HEADER_LIMIT = 16384
_CHUNK_SIZE = 8192
_TOTAL_TIMEOUT = 8.0
_WIRE_LIMIT = MAX_TORRENT_BYTES + 4 * _HEADER_LIMIT
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")
# Also reject special-use/transition ranges whose classification has varied by Python version.
_V6_EXCLUDED = tuple(map(ipaddress.IPv6Network, ("2001::/23", "2001:db8::/32", "2002::/16", "3ffe::/16", "3fff::/20")))
_V4_EXCLUDED = tuple(map(ipaddress.IPv4Network, ("192.0.0.0/24", "192.88.99.0/24")))


class EnclosureSourceBusy(RuntimeError):
    """The server requested that this batch stop. No request details."""


def _parts(value: str) -> tuple[str, str, str] | None:
    # Inspect the raw authority and path before httpx can normalize dot segments,
    # userinfo, escapes or whitespace. Bare IPs, aliases with trailing dots, and
    # non-default ports are not an enclosure authority.
    if (not 1 <= len(value) <= 2048 or not value.startswith("https://")
            or not value.isascii() or any(not 33 <= ord(c) <= 126 for c in value)
            or "#" in value or "\\" in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    authority = _AUTHORITY.fullmatch(parts.netloc)
    if not authority:
        return None
    host = authority["host"].lower()
    labels = host.split(".")
    if (len(host) > 253 or not all(_LABEL.fullmatch(label) for label in labels)
            or not labels[-1][0].isalpha()
            or host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion", ".test", ".invalid", ".example"))):
        return None
    return host, parts.path, parts.query


def validate_enclosure_path(path: str) -> bool:
    return len(path) <= 1024 and bool(_PATH.fullmatch(path))


def enclosure_source_allowed(source_url: str) -> bool:
    return _parts(source_url) is not None


def enclosure_url(source_url: str, configured_path: str, candidate: str) -> httpx.URL | None:
    """Validate first, then pass the URL to read_enclosure; no redirects or URL discovery."""
    if not validate_enclosure_path(configured_path):
        return None
    source = _parts(source_url)
    item = _parts(candidate)
    if (source is None or item is None or item[0] != source[0] or item[1] != configured_path
            or ("?" in candidate and not item[2])):
        return None
    host, path, query = item
    if query:
        if len(query) > 1024 or not _QUERY.fullmatch(query):
            return None
        if any(int(match[1], 16) < 32 or int(match[1], 16) == 127 for match in _ESCAPE.finditer(query)):
            return None
    return httpx.URL(f"https://{host}{path}" + (f"?{query}" if query else ""))


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified):
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return address in _GLOBAL_V6 and not any(address in network for network in _V6_EXCLUDED)
    return not any(address in network for network in _V4_EXCLUDED)


async def _resolve_pin(host: str) -> tuple[str, socket.AddressFamily] | None:
    answers = await asyncio.get_running_loop().getaddrinfo(
        host + ".", 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
    )
    if not (0 < len(answers) <= 64):
        return None
    candidates: set[tuple[str, socket.AddressFamily]] = set()
    for family, _, _, _, peer in answers:
        if (family not in (socket.AF_INET, socket.AF_INET6) or peer[1] != 443
                or (family == socket.AF_INET6 and (len(peer) < 4 or peer[3] or "%" in peer[0]))):
            return None
        address = ipaddress.ip_address(peer[0])
        if address.version != (4 if family == socket.AF_INET else 6) or not _is_public(address):
            # Don't cherry-pick from mixed public/private or transition answers.
            return None
        candidates.add((str(address), family))
    return min(candidates, key=lambda item: (item[1] != socket.AF_INET, item[0]))


def _acceptable(response: h11.Response) -> bool:
    headers: dict[bytes, list[bytes]] = {}
    for key, value in response.headers:
        headers.setdefault(key, []).append(value.strip().lower())
    content_length = headers.get(b"content-length", [])
    return (
        response.status_code == 200
        and headers.get(b"content-type") == [_MIME]
        and headers.get(b"content-encoding", [b"identity"]) == [b"identity"]
        and b"content-range" not in headers
        and not (content_length and b"transfer-encoding" in headers)
        and (not content_length or (
            len(content_length) == 1 and bool(re.fullmatch(rb"[0-9]{1,8}", content_length[0]))
            and 1 <= int(content_length[0]) <= MAX_TORRENT_BYTES
        ))
    )


async def _body(reader: asyncio.StreamReader, connection: h11.Connection) -> bytes | None:
    head = bytearray()
    while b"\r\n\r\n" not in head:
        chunk = await reader.read(_CHUNK_SIZE)
        if not chunk:
            return None
        head.extend(chunk)
        if (header_end := head.find(b"\r\n\r\n")) >= 0:
            if header_end + 4 > _HEADER_LIMIT:
                return None
        elif len(head) >= _HEADER_LIMIT:
            return None
    connection.receive_data(bytes(head))
    response = connection.next_event()
    if isinstance(response, h11.Response) and response.status_code in (429, 503):
        raise EnclosureSourceBusy("registered_enclosure_source_busy")
    if not isinstance(response, h11.Response) or not _acceptable(response):
        return None
    wire = len(head)
    body = bytearray()
    while True:
        event = connection.next_event()
        if event is h11.NEED_DATA:
            packet = await reader.read(_CHUNK_SIZE)
            if not packet:
                # Signal EOF, including for identities delimited by connection close.
                connection.receive_data(b"")
                event = connection.next_event()
                if event is h11.NEED_DATA:
                    return None
            else:
                wire += len(packet)
                if wire > _WIRE_LIMIT:
                    return None
                connection.receive_data(packet)
                continue
        if isinstance(event, h11.Data):
            if len(body) + len(event.data) > MAX_TORRENT_BYTES:
                return None
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            if event.headers or connection.trailing_data[0]:
                return None
            return bytes(body) if body else None
        else:
            return None


async def read_enclosure(url: httpx.URL) -> bytes | None:
    """Read a validated enclosure URL. No retry, proxy, decoding or forwarded credentials."""
    # Validate syntax again so mistakes in the caller can't turn this into a
    # malformed request, even though only the caller knows the allowed path.
    text = str(url)
    canonical = enclosure_url(text, url.path, text)
    if canonical != url:
        return None
    try:
        async with asyncio.timeout(_TOTAL_TIMEOUT):
            pin = await _resolve_pin(url.host)
            if pin is None:
                return None
            ip, family = pin
            context = ssl.create_default_context()
            reader, writer = await asyncio.open_connection(
                ip, 443, family=family, flags=socket.AI_NUMERICHOST, ssl=context,
                server_hostname=url.host, ssl_shutdown_timeout=1.0, limit=_HEADER_LIMIT,
            )
            try:
                protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=_HEADER_LIMIT)
                request = protocol.send(h11.Request(method=b"GET", target=url.raw_path, headers=[
                    (b"Host", url.raw_host), (b"Accept", _MIME),
                    (b"Accept-Encoding", b"identity"), (b"Connection", b"close"),
                ]))
                if request is None:
                    return None
                end = protocol.send(h11.EndOfMessage())
                writer.write(request + (end or b""))
                await writer.drain()
                return await _body(reader, protocol)
            finally:
                writer.close()
    except (OSError, TimeoutError, ValueError, h11.ProtocolError):
        # The query might be signed. Never propagate the URL or an exception
        # whose text could echo the original request or a response header.
        return None

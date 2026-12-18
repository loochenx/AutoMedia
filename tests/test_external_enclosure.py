"""No sockets: exercise exact wire parsing and transport pin parameters offline."""
import asyncio
import socket
import ssl
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts.torrent_manifest import MAX_TORRENT_BYTES
from app.services import external_enclosure as client


SOURCE = "https://INDEXER.example.org/feed"
CANDIDATE = "https://indexer.example.org/download/file"
PATH = "/download/file"


@pytest.mark.parametrize("value", [
    "//indexer.example.org/download/file", "http://indexer.example.org/download/file",
    "https://user@indexer.example.org/download/file", "https://indexer.example.org:444/download/file",
    "https://indexer.example.org./download/file", "https://different.indexer.example.org/download/file",
    "https://indexer.example.org.evil.net/download/file", f"{CANDIDATE}#same",
    f"{CANDIDATE}?q=%0D%0A", f"{CANDIDATE}?q=wrong%z9", f"{CANDIDATE}?q=not visible",
    f"{CANDIDATE}?q={'a' * 1024}", f"{CANDIDATE}?", f" {CANDIDATE}",
    "https://indexer.example.org/download/%66ile", "https://indexer.example.org/download/a/../file",
    "https://indexer.example.org/download//file", "https://indexer.example.org\\@localhost/download/file",
    "https://[/download/file",
])
def test_rejects_other_authority_or_noncanonical_target(value):
    assert client.enclosure_url(SOURCE, PATH, value) is None


@pytest.mark.parametrize("source", [
    "https://localhost/", "https://host.local/", "https://host.home.arpa/",
    "https://10.1.0.3/", "https://[2001:4860:4860::1]/", "https://[/",
    "https://user:password@indexer.example.org/", "http://indexer.example.org/",
])
def test_known_unsupported_registration(source):
    assert not client.enclosure_source_allowed(source)


@pytest.mark.parametrize("path", ["", "/", "/x/../file", "/./test", "/%2Ffile", "//file", "/a?query", "/a b"])
def test_configured_path_is_canonical_literal(path):
    assert not client.validate_enclosure_path(path)


def test_validated_url_preserves_only_item_supplied_query():
    assert client.enclosure_source_allowed(SOURCE + "?token=feed-secret")
    url = client.enclosure_url(SOURCE + "?token=feed-secret", PATH, CANDIDATE.replace(".org/", ".org:443/") + "?sig=x%2F+Y&topic=a")
    assert url == httpx.URL(CANDIDATE + "?sig=x%2F+Y&topic=a")
    assert url.raw_path == b"/download/file?sig=x%2F+Y&topic=a"


def a(ip, *, family=socket.AF_INET, scope=0):
    peer = (ip, 443) if family == socket.AF_INET else (ip, 443, 0, scope)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", peer)


class Writer:
    def __init__(self):
        self.request = b""
        self.closed = False

    def write(self, data):
        assert not self.request
        self.request = data

    async def drain(self):
        pass

    def close(self):
        self.closed = True


async def fake_read(monkeypatch, response, *, records=None, url=None):
    # getaddrinfo belongs to this exact loop, ensuring no system DNS or connection.
    dns = AsyncMock(return_value=records if records is not None else [a("93.184.216.34")])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    writer = Writer()
    reader = asyncio.StreamReader()
    reader.feed_data(response)
    reader.feed_eof()
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    return await client.read_enclosure(url or client.enclosure_url(SOURCE, PATH, CANDIDATE)), connect, writer, dns


STANDARD = b"HTTP/1.1 200 OK\r\nContent-Type: application/x-bittorrent\r\n"


def test_dns_pin_and_real_tls_context_no_log(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    url = client.enclosure_url(SOURCE + "?token=feed-secret", PATH, CANDIDATE + "?sig=private-query")
    result, connect, writer, dns = asyncio.run(fake_read(monkeypatch,
        STANDARD + b"Content-Length: 3\r\n\r\nabc",
        records=[a("2606:4700::1111", family=socket.AF_INET6), a("93.184.216.34")], url=url))
    assert result == b"abc" and writer.closed
    dns.assert_awaited_once_with("indexer.example.org.", 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    connect.assert_awaited_once()
    args, opts = connect.await_args
    assert args == ("93.184.216.34", 443)
    assert opts["flags"] == socket.AI_NUMERICHOST and opts["family"] == socket.AF_INET
    assert opts["server_hostname"] == "indexer.example.org"
    assert opts["ssl"].verify_mode == ssl.CERT_REQUIRED and opts["ssl"].check_hostname
    assert writer.request == (
        b"GET /download/file?sig=private-query HTTP/1.1\r\nHost: indexer.example.org\r\n"
        b"Accept: application/x-bittorrent\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    )
    assert "private-query" not in caplog.text and "feed-secret" not in caplog.text


@pytest.mark.parametrize("record", [
    a("127.0.0.1"), a("169.254.169.254"), a("10.0.0.3"), a("100.64.0.1"), a("224.0.0.1"), a("192.0.2.1"),
    a("64:ff9b::a9fe:a9fe", family=socket.AF_INET6), a("2002:a9fe:a9fe::1", family=socket.AF_INET6),
    a("::ffff:93.184.216.34", family=socket.AF_INET6), a("fe80::1", family=socket.AF_INET6, scope=9),
    a("fd00:ec2::254", family=socket.AF_INET6), a("3fff::1", family=socket.AF_INET6),
])
def test_mixed_or_special_dns_blocks_all_connection_attempts(monkeypatch, record):
    data, connect, writer, _ = asyncio.run(fake_read(monkeypatch, b"", records=[a("93.184.216.34"), record]))
    assert data is None and not writer.request
    connect.assert_not_awaited()


@pytest.mark.parametrize("response", [
    b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\nabc",
    b"HTTP/1.1 100 Continue\r\n\r\n" + STANDARD + b"\r\nabc",
    b"HTTP/1.1 206 Partial Content\r\nContent-Type: application/x-bittorrent\r\n\r\nabc",
    STANDARD + b"Content-Encoding: gzip\r\n\r\nabc",
    STANDARD + b"Content-Type: application/x-bittorrent\r\n\r\nabc",
    STANDARD + b"Content-Range: bytes 0-3/300\r\n\r\nabc",
    STANDARD + f"Content-Length: {MAX_TORRENT_BYTES + 1}\r\n\r\n".encode(),
    STANDARD + b"Content-Length: 99\r\n\r\nabc",
    STANDARD + b"Content-Length: 3\r\n\r\nabcunwanted",
    STANDARD + b"Content-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
    STANDARD + b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\nX-Trailer: ignored\r\n\r\n",
    STANDARD + b"\r\n" + b"a" * (MAX_TORRENT_BYTES + 1),
    STANDARD + b"Z: " + b"a" * 16384 + b"\r\n\r\nabc",
])
def test_response_constraints(monkeypatch, response):
    data, connect, writer, _ = asyncio.run(fake_read(monkeypatch, response))
    assert data is None and writer.closed
    connect.assert_awaited_once()


@pytest.mark.parametrize("code", [429, 503])
def test_retryable_status_stops_batch_without_leaking_response(monkeypatch, code):
    with pytest.raises(client.EnclosureSourceBusy, match="^registered_enclosure_source_busy$"):
        asyncio.run(fake_read(monkeypatch, f"HTTP/1.1 {code} Busy\r\nX-Secret: private\r\n\r\n".encode()))


@pytest.mark.parametrize("payload", [
    b"Content-Length: 3\r\n\r\nabc",
    b"\r\nabc",
    b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
])
def test_valid_identity_framing_and_ipv6_pin(monkeypatch, payload):
    result, connect, writer, _ = asyncio.run(fake_read(monkeypatch, STANDARD + payload,
        records=[a("2606:4700::1111", family=socket.AF_INET6)]))
    assert result == b"abc" and writer.closed
    assert connect.await_args.args == ("2606:4700::1111", 443)
    assert connect.await_args.kwargs["family"] == socket.AF_INET6


def test_connect_failure_never_retries_next_ip(monkeypatch):
    async def run():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(
            return_value=[a("93.184.216.34"), a("8.8.8.8")]))
        connect = AsyncMock(side_effect=ssl.SSLCertVerificationError("SECRET"))
        monkeypatch.setattr(asyncio, "open_connection", connect)
        assert await client.read_enclosure(client.enclosure_url(SOURCE, PATH, CANDIDATE)) is None
        connect.assert_awaited_once()
    asyncio.run(run())


def test_absolute_deadline_even_when_dns_hangs(monkeypatch):
    async def run():
        async def never(*args, **kw):
            await asyncio.Future()
        monkeypatch.setattr(client, "_TOTAL_TIMEOUT", .01)
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", never)
        assert await client.read_enclosure(client.enclosure_url(SOURCE, PATH, CANDIDATE)) is None
    asyncio.run(run())

def test_absolute_deadline_covers_response_body_and_closes(monkeypatch):
    async def run():
        monkeypatch.setattr(client, "_TOTAL_TIMEOUT", .05)
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=[a("93.184.216.34")]))
        reader = asyncio.StreamReader()
        reader.feed_data(STANDARD + b"Content-Length: 100\r\n\r\npartial")
        writer = Writer()
        connect = AsyncMock(return_value=(reader, writer))
        monkeypatch.setattr(asyncio, "open_connection", connect)
        assert await client.read_enclosure(client.enclosure_url(SOURCE, PATH, CANDIDATE)) is None
        assert writer.closed
        connect.assert_awaited_once()
    asyncio.run(run())

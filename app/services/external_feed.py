"""Bounded feed client; item attachments are only candidates for a separate opt-in adapter."""

import asyncio
import ipaddress
import re
import socket
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, unquote_plus, urlencode
from xml.etree import ElementTree as ET

import httpx

from app.contracts.external_sources import ExternalSourceTest, RegisteredSourceCredentials
from app.contracts.torrent_manifest import MAX_TORRENT_BASE64, magnet_info_hash, verified_cacheable_torrent
from app.domain import (
    ResourceLinkReference,
    download_link_filename,
    download_link_hash,
    download_link_size,
    extract_resource_references,
    is_115_share,
    safe_urlsplit,
    url_scheme,
)
from app.pipeline_store import iso, utcnow
from app.retry_after import delta_seconds, not_before
from app.security import redact_sensitive
from app.services.external_enclosure import enclosure_url
from app.services.pansou import PansouSearchEngine
from app.services.replacement_sources import replacement_source_key
from app.services.resource_labels import source_key

MAX_BYTES = 4 * 1024 * 1024
MAX_ITEMS = 1000
_ERRORS = {
    "invalid_address": (422, "请填写有效的 HTTP 或 HTTPS 地址"),
    "invalid_token": (422, "请检查来源密钥"),
    "invalid_enclosure": (422, "种子附件需要公网 HTTPS 来源和一个固定路径，例如 /download"),
    "credentials_missing": (409, "请重新填写来源地址和密钥"),
    "not_found": (404, "来源不存在"),
    "disabled": (409, "来源已停用"),
    "changed": (409, "来源配置已变更"),
    "unauthorized": (502, "来源认证失败，请检查密钥"),
    "rate_limited": (429, "来源请求过于频繁，请稍后再试"),
    "unavailable": (502, "无法连接来源，请检查地址和网络"),
    "invalid_feed": (502, "无法识别来源返回的数据"),
    "too_large": (502, "来源返回的数据过多，请缩小范围"),
    "unsupported_search": (502, "来源不支持关键词搜索"),
}


class ExternalSourceError(RuntimeError):
    def __init__(self, code: str, retry_at: str | None = None):
        self.code = code
        self.retry_at = retry_at
        self.status, message = _ERRORS[code]
        super().__init__(message)


def _check_feed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        raise ExternalSourceError("invalid_address")


async def _feed_targets(url: httpx.URL, proxy: str | None) -> tuple[httpx.URL, ...]:
    try:
        literal = ipaddress.ip_address(url.host)
    except ValueError:
        pass
    else:
        _check_feed_ip(literal)
        return (url,)

    try:
        answers = await asyncio.get_running_loop().getaddrinfo(
            url.raw_host.decode("ascii"), url.port or (443 if url.scheme == "https" else 80),
            type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
        )
    except OSError:
        raise ExternalSourceError("unavailable") from None
    if not answers:
        raise ExternalSourceError("unavailable")
    for family, _, _, _, peer in answers:
        if family not in (socket.AF_INET, socket.AF_INET6) or (family == socket.AF_INET6 and (len(peer) != 4 or peer[-1])):
            raise ExternalSourceError("invalid_address")
        _check_feed_ip(ipaddress.ip_address(peer[0]))
    # Pin direct connections to a validated answer. A configured proxy
    # resolves the origin itself and must enforce its own address policy.
    if proxy:
        return (url,)
    addresses = dict.fromkeys(row[4][0] for row in sorted(answers, key=lambda row: row[0] != socket.AF_INET))
    return tuple(url.copy_with(host=address) for address in addresses)


def public_address(source: ExternalSourceTest) -> str:
    try:
        url = httpx.URL(source.url)
    except (httpx.InvalidURL, ValueError):
        raise ExternalSourceError("invalid_address") from None
    if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
            or url.fragment or "\\" in source.url or "%" in url.host or url.port == 0):
        raise ExternalSourceError("invalid_address")
    # Private NAS endpoints are supported. Reject special addresses including
    # local metadata services and never redirect requests carrying credentials.
    try:
        ip = ipaddress.ip_address(url.host)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", url.raw_host.decode()):
            raise ExternalSourceError("invalid_address") from None
    else:
        _check_feed_ip(ip)
    if source.token and (not source.token.isascii() or not source.token.isprintable()):
        raise ExternalSourceError("invalid_token")
    return f"{url.scheme}://{url.netloc.decode()}"


@dataclass(frozen=True)
class Entry:
    title: str
    link: ResourceLinkReference
    published: str | None
    inline: tuple[bytes, str] | None = field(default=None, repr=False)
    enclosure: httpx.URL | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Feed:
    entries: dict[str, Entry]
    unsupported: int
    etag: str | None
    last_modified: str | None


def _date(value: str) -> datetime | None:
    try:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = parsedate_to_datetime(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (OverflowError, TypeError, ValueError):
        return None


def _retry_after(value: str) -> str | None:
    now = utcnow()
    seconds = delta_seconds(value)
    if seconds is not None:
        return iso(not_before(now, seconds))
    date = _date(value) if len(value) <= 128 else None
    return iso(date) if date else None


_ATOM = "{http://www.w3.org/2005/Atom}"


class _FeedNode(ET.Element):
    __slots__ = ("original_tag",)

    original_tag: str


class _SafeTree(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str, system: str) -> None:
        raise ExternalSourceError("invalid_feed")


def _xml(data: bytes) -> ET.Element:
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(target=_SafeTree(element_factory=_FeedNode)))
    except (ET.ParseError, LookupError, ValueError):
        raise ExternalSourceError("invalid_feed") from None
    for element in root.iter():
        if isinstance(element, _FeedNode):
            element.original_tag = element.tag
        element.tag = element.tag.rsplit("}", 1)[-1].lower()
        if element.tag == "error":
            code = element.get("code")
            if code in {"100", "101", "102", "401", "403"}:
                raise ExternalSourceError("unauthorized")
            if code in {"429", "910"}:
                raise ExternalSourceError("rate_limited")
            raise ExternalSourceError("unavailable")
    return root


def _caps(root: ET.Element) -> list[str]:
    if root.tag != "caps":
        raise ExternalSourceError("invalid_feed")
    for name, mode in (("tv-search", "tvsearch"), ("search", "search")):
        node = root.find(f"searching/{name}")
        if node is None or node.get("available", "").lower() not in {"yes", "1", "true"}:
            continue
        params = {s.strip().lower() for s in node.get("supportedParams", "q").split(",")}
        if "q" in params:
            return [mode, *sorted(params & {"season", "ep"})]
    raise ExternalSourceError("unsupported_search")


def _values(item: ET.Element) -> Iterator[str]:
    for part in item:
        if part.tag in {"link", "enclosure", "magneturl", "guid"}:
            value = (part.get("href") or part.get("url") or part.text or "").strip()
        elif part.tag == "attr" and part.get("name", "").lower() == "magneturl":
            value = part.get("value", "")
        elif part.tag in {"description", "content", "encoded", "summary"}:
            if part.get("type", "").strip().lower() == "application/x-bittorrent":
                # Never parse binary content as link text, nor follow content@src.
                continue
            value = "".join(part.itertext())
            if len(value) <= 32768:
                # Avoid extracting lookalikes inside longer, unsupported URLs.
                yield re.sub(r"https?://[^\s<>\"']+", lambda m: m[0] if is_115_share(m[0]) else " ", value)
            for anchor in part.iter("a"):
                yield anchor.get("href", "")
            continue
        else:
            continue
        if url_scheme(value) in {"magnet", "ed2k"} or is_115_share(value, allow_code115=True):
            yield value


def _canonical(ref: ResourceLinkReference) -> ResourceLinkReference | None:
    raw = ref.url
    # Tracker lists may dominate a magnet. Bound the incoming field in
    # _feed and apply the storage limit after stripping the trackers.
    if len(raw) > 8192 and ref.transfer_type != "magnet":
        return None
    if is_115_share(raw, allow_code115=True):
        parts = safe_urlsplit(raw)
        code = parts.netloc if parts.scheme == "code115" else parts.path.rstrip("/").split("/")[-1]
        if re.fullmatch(r"[a-zA-Z0-9_-]+", code):
            return ResourceLinkReference(f"https://115cdn.com/s/{code}", ref.access_code)
    if not download_link_hash(raw):
        return None
    if ref.transfer_type == "magnet":
        # Keep filename evidence, never copy private tracker URLs or invent a
        # filename from the caption. Base32 and hexadecimal identify one job.
        digest = replacement_source_key(raw).split(":", 1)[1]
        link = "magnet:?xt=urn:btih:" + digest
        params = {}
        if filename := download_link_filename(raw):
            params["dn"] = filename
        if size := download_link_size(raw):
            params["xl"] = str(size)
        if params:
            link += "&" + urlencode(params)
        return ResourceLinkReference(link, transfer_type="magnet") if len(link) <= 8192 else None
    if ref.transfer_type == "ed2k" and download_link_size(raw) and download_link_filename(raw):
        return ResourceLinkReference("|".join(raw.split("|")[:5]) + "|/", transfer_type="ed2k")
    return None


def _inline_atom(item: ET.Element, expected_key: str) -> tuple[bytes, str] | None:
    """RFC 4287 §4.1.3.3: binary content is inline base64 only in the absence of src."""
    if getattr(item, "original_tag", None) != _ATOM + "entry":
        return None
    contents = [part for part in item if getattr(part, "original_tag", None) == _ATOM + "content"]
    links = [part for part in item if getattr(part, "original_tag", None) == _ATOM + "link"
             and url_scheme(part.get("href", "")) == "magnet"]
    if len(contents) != 1 or len(links) != 1 or links[0].get("rel", "alternate") not in {"alternate", "enclosure"}:
        return None
    part, link = contents[0], links[0].get("href", "").strip()
    if (len(link) > 8192 or part.get("type", "").strip().lower() != "application/x-bittorrent" or "src" in part.attrib
            or len(part) or not part.text or len(part.text) > MAX_TORRENT_BASE64 * 2
            or source_key(replacement_source_key(link)) != expected_key):
        return None
    # Only XML whitespace may separate standard Base64 lines. The verifier
    # enforces decoded size, full layout and original magnet scope before storage.
    try:
        return verified_cacheable_torrent(link, re.sub(r"[ \r\n\t]", "", part.text))
    except ValueError:
        return None


_TORZNAB = "{http://torznab.com/schemas/2015/feed}"


def _private_attachment_query(query: bytes, secrets: set[str]) -> bool:
    """Inspect, never log, a bounded signed query before it can reach transport.

    Check literal and form-decoded values, including nested escapes. A final
    undecodable/over-nested value is ambiguous and the attachment is skipped.
    """
    if not query or not secrets:
        return False
    frontier = {query.decode("ascii")}
    seen: set[str] = set()
    for _ in range(4):
        if any(secret in value for value in frontier for secret in secrets):
            return True
        seen.update(frontier)
        try:
            # Form-decoding must map input '+' to a space *before* expanding
            # escapes so '%2B' can still be a literal '+' in the same value.
            frontier = {decoder(value, errors="strict") for value in frontier
                        for decoder in (unquote, unquote_plus)} - seen
        except UnicodeDecodeError:
            return True
        if not frontier:
            return False
    return True


def _enclosure(item: ET.Element, root: ET.Element, source: RegisteredSourceCredentials,
               key: str, secrets: set[str]) -> httpx.URL | None:
    """Accept bound attachment metadata from a single real entry, not arbitrary link text."""
    if not source.enclosurePath:
        return None
    original = getattr(item, "original_tag", None)
    binary, magnets, hashes = [], [], []
    if getattr(root, "original_tag", None) == _ATOM + "feed" and original == _ATOM + "entry":
        for part in item:
            if getattr(part, "original_tag", None) != _ATOM + "link":
                continue
            if part.get("rel", "alternate") == "enclosure" and part.get("type", "").strip().lower() == "application/x-bittorrent":
                binary.append(part.get("href", ""))
            elif part.get("rel", "alternate") == "alternate" and url_scheme(part.get("href", "")) == "magnet":
                magnets.append(part.get("href", ""))
    elif getattr(root, "original_tag", None) == "rss" and original == "item":
        for part in item:
            tag = getattr(part, "original_tag", None)
            if tag == "enclosure" and part.get("type", "").strip().lower() == "application/x-bittorrent":
                binary.append(part.get("url", ""))
            elif tag in {"link", "magneturl"} and url_scheme(part.text or "") == "magnet":
                magnets.append((part.text or "").strip())
            elif source.kind == "torznab" and tag == _TORZNAB + "attr":
                if part.get("name", "").casefold() == "magneturl":
                    magnets.append(part.get("value", ""))
                elif part.get("name", "").casefold() == "infohash":
                    hashes.append(part.get("value", ""))
    if len(binary) != 1 or len(magnets) != 1 or len(hashes) > 1:
        return None
    try:
        identity = magnet_info_hash(magnets[0]).hex()
        if key != source_key(f"magnet:{identity}") or (hashes and
                magnet_info_hash("magnet:?xt=urn:btih:" + hashes[0]).hex() != identity):
            return None
        url = enclosure_url(source.url, source.enclosurePath, binary[0])
        return url if url is not None and not _private_attachment_query(url.query, secrets) else None
    except ValueError:
        return None


def _feed(root: ET.Element, headers: httpx.Headers, source: ExternalSourceTest) -> Feed:
    if root.tag == "rss" and (channel := root.find("channel")) is not None:
        items = channel.findall("item")
    elif root.tag == "feed":
        items = root.findall("entry")
    else:
        raise ExternalSourceError("invalid_feed")
    if len(items) > MAX_ITEMS:
        raise ExternalSourceError("too_large")
    entries: dict[str, Entry] = {}
    unsupported = 0
    # A title filter is expected to occur in the results. Keep unknown
    # parameters private, including repeated values and explicit credentials.
    secrets = {value for key, value in httpx.URL(source.url).params.multi_items()
               if key.casefold() not in {"q", "query", "keyword", "keywords", "search"}
               and len(value) >= 4}
    if source.token:
        secrets.add(source.token)
    # Short private feed parameters are filtered too for attachment forwarding;
    # do not change which search results the regular feed ingester accepts.
    attachment_secrets = secrets | {value for key, value in httpx.URL(source.url).params.multi_items()
        if value and key.casefold() not in {"q", "query", "keyword", "keywords", "search"}}
    for item in items:
        title = redact_sensitive((item.findtext("title") or "").strip()[:512])
        title = re.split(r"(?i)https?://|magnet:|ed2k:|code115:", title, maxsplit=1)[0].strip()
        date = _date(item.findtext("pubdate") or item.findtext("published") or item.findtext("updated") or "")
        found = False
        item_keys: set[str] = set()
        prior_keys: set[str] = set()
        for value in _values(item):
            if not title or len(value) > 32768:
                continue
            for ref in extract_resource_references(value):
                link = _canonical(ref)
                if not link or any(s in title or s in link.url or s == link.access_code for s in secrets):
                    continue
                found = True
                key = source_key(replacement_source_key(link.url))
                if key not in item_keys and key in entries:
                    prior_keys.add(key)
                item_keys.add(key)
                if key not in entries or (link.access_code and not entries[key].link.access_code):
                    entries[key] = Entry(title, link, iso(date) if date else None)
                if len(entries) > MAX_ITEMS:
                    raise ExternalSourceError("too_large")
        if source.kind == "rss" and getattr(root, "original_tag", None) == _ATOM + "feed":
            # A duplicate item may be a contradictory edition. Never combine a
            # link from one item with a payload from another.
            for key in prior_keys:
                if entries[key].inline:
                    entries[key] = replace(entries[key], inline=None)
            if len(item_keys) == 1 and not prior_keys:
                key = next(iter(item_keys))
                if inline := _inline_atom(item, key):
                    entries[key] = replace(entries[key], inline=inline)
        if isinstance(source, RegisteredSourceCredentials) and source.enclosurePath:
            for key in prior_keys:
                if entries[key].enclosure:
                    entries[key] = replace(entries[key], enclosure=None)
            if len(item_keys) == 1 and not prior_keys:
                key = next(iter(item_keys))
                if not entries[key].inline and (attachment := _enclosure(item, root, source, key, attachment_secrets)):
                    entries[key] = replace(entries[key], enclosure=attachment)
        unsupported += int(not found)

    def validator(name: str) -> str | None:
        value = headers.get(name, "")
        if value and len(value) <= 512 and value.isascii() and value.isprintable() and not any(s in value for s in secrets):
            return value
        return None

    return Feed(entries, unsupported, validator("etag"), validator("last-modified"))


class FeedClient:
    def __init__(self, source: ExternalSourceTest, proxy: str | None, checkpoint: Callable[[], None] | None):
        address = public_address(source)
        self.source = source
        normalized_proxy = (proxy or "").strip() or None
        self.proxy = None if PansouSearchEngine._is_private_endpoint(address) else normalized_proxy
        self.checkpoint = checkpoint

    async def _get(
        self, params: dict[str, str], validators: dict[str, str] | None = None,
    ) -> tuple[ET.Element, httpx.Headers] | None:
        url = httpx.URL(self.source.url)
        headers = {"Accept-Encoding": "identity", **(validators or {})}
        if token := self.source.token:
            if self.source.kind == "torznab":
                params["apikey"] = token
            else:
                headers["Authorization"] = f"Bearer {token}"
        if params:
            url = url.copy_merge_params(params)
        if self.checkpoint:
            self.checkpoint()
        try:
            async with asyncio.timeout(30):
                targets = await _feed_targets(url, self.proxy)
                headers["Host"] = url.netloc.decode("ascii")
                extensions = {"sni_hostname": url.raw_host.decode("ascii")}
                async with httpx.AsyncClient(
                    proxy=self.proxy, follow_redirects=False, trust_env=False, timeout=15,
                ) as client, AsyncExitStack() as stack:
                    for target in targets:
                        try:
                            response = await stack.enter_async_context(
                                client.stream("GET", target, headers=headers, extensions=extensions)
                            )
                        except (httpx.ConnectError, httpx.ConnectTimeout):
                            # Only connection establishment may try another validated
                            # address. Never retry a response or a read/write error.
                            continue
                        break
                    else:
                        raise ExternalSourceError("unavailable")
                    if response.status_code == 304 and validators:
                        return None
                    if response.status_code in {401, 403}:
                        raise ExternalSourceError("unauthorized")
                    if response.status_code in {429, 503}:
                        raise ExternalSourceError(
                            "rate_limited" if response.status_code == 429 else "unavailable",
                            _retry_after(response.headers.get("retry-after", "")),
                        )
                    if response.status_code != 200:
                        raise ExternalSourceError("unavailable")
                    data = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > MAX_BYTES:
                            raise ExternalSourceError("too_large")
                        data.extend(chunk)
                    return _xml(bytes(data)), response.headers
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
            raise ExternalSourceError("unavailable") from None

    async def capabilities(self) -> list[str]:
        response = await self._get({"t": "caps"})
        assert response is not None
        return _caps(response[0])

    async def search(self, caps: list[str], query: str, season: int | None, episode: int | None) -> Feed:
        params = {"t": caps[0], "q": query}
        if caps[0] == "tvsearch":
            if season is not None and "season" in caps:
                params["season"] = str(season)
            if episode is not None and "ep" in caps:
                params["ep"] = str(episode)
        response = await self._get(params)
        assert response is not None
        return _feed(*response, self.source)

    async def poll(self, etag: str | None = None, modified: str | None = None) -> Feed | None:
        validators = {}
        if etag:
            validators["If-None-Match"] = etag
        if modified:
            validators["If-Modified-Since"] = modified
        response = await self._get({}, validators)
        return _feed(*response, self.source) if response else None

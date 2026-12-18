"""Read a bounded local BEP 3 manifest. Network locations are never followed.

The magnet's v1 infohash authenticates the exact encoded info dictionary,
not the display name or a client-provided file list. Preview is deliberately
narrow: one feature video plus small, explicit extras, not multi-episode packs.
"""
import base64
import binascii
from dataclasses import dataclass
import hashlib
from pathlib import PurePosixPath
import re
import unicodedata
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from app.contracts.episode_identity import digest
from app.domain import VIDEO_EXTENSIONS

MAX_TORRENT_BYTES = 256 * 1024
MAX_TORRENT_BASE64 = 4 * ((MAX_TORRENT_BYTES + 2) // 3)
_MAX_FILES = 128
_MAX_LENGTH = 1 << 50
_MAX_SAMPLE_BYTES = 64 * 1024 * 1024
_MAX_OTHER_BYTES = 4 * 1024 * 1024
_RELEASE_SEPARATORS = re.compile(r"[. _-]+")

type ManifestProvenance = Literal["user_upload_v1", "registered_archive", "registered_history", "source_payload", "unknown"]

type BValue = bytes | int | list[BValue] | dict[bytes, BValue]

_INVALID = "种子文件格式无效或超出可核对范围。"
_UNSAFE_PATH = "种子含不明确或不受支持的路径，不能核对。"
_UNSUPPORTED = "仅支持一部正片和少量明确的样片或说明文件，未登记下载。"


@dataclass(frozen=True)
class TorrentEvidence:
    info_hash: str
    name: str
    main_path: str
    main_size: int
    file_count: int
    total_bytes: int
    fingerprint: str
    layout_fingerprint: str


class _Reader:
    """Strict bencode with fixed read/allocation limits and a raw info span."""

    def __init__(self, data: bytes):
        self.raw = data
        self.pos = 0
        self.tokens = 0
        self.info_span: tuple[int, int] | None = None

    def _digits(self, sep: bytes, *, signed: bool = False) -> int:
        end = self.raw.find(sep, self.pos, self.pos + 19)
        if end < 0:
            raise ValueError(_INVALID)
        digits = self.raw[self.pos:end]
        pattern = rb"(?:0|-?[1-9][0-9]*)" if signed else rb"(?:0|[1-9][0-9]*)"
        if not re.fullmatch(pattern, digits):
            raise ValueError(_INVALID)
        self.pos = end + 1
        return int(digits)

    def read(self, depth: int = 0) -> BValue:
        self.tokens += 1
        if self.tokens > 8192 or depth > 20:
            raise ValueError(_INVALID)
        head = self.raw[self.pos:self.pos + 1]
        if head.isdigit():
            size = self._digits(b":")
            end = self.pos + size
            if end > len(self.raw):
                raise ValueError(_INVALID)
            start, self.pos = self.pos, end
            return self.raw[start:end]
        self.pos += 1
        if head == b"i":
            return self._digits(b"e", signed=True)
        if head == b"l":
            entries = []
            while self.raw[self.pos:self.pos + 1] != b"e":
                entries.append(self.read(depth + 1))
            self.pos += 1
            return entries
        if head != b"d":
            raise ValueError(_INVALID)
        items: dict[bytes, BValue] = {}
        last = None
        while self.raw[self.pos:self.pos + 1] != b"e":
            key = self.read(depth + 1)
            if not isinstance(key, bytes) or (last is not None and key <= last):
                raise ValueError(_INVALID)
            start = self.pos
            items[key] = self.read(depth + 1)
            if depth == 0 and key == b"info":
                self.info_span = (start, self.pos)
            last = key
        self.pos += 1
        return items


def magnet_info_hash(url: str) -> bytes:
    """Read a magnet eligible for manifest verification and submission."""
    return _read_info_hash(url, require_whole_bundle=True)


def catalog_magnet_info_hash(url: str) -> bytes:
    """Compare an existing catalog alias without authorizing or resolving it."""
    return _read_info_hash(url, require_whole_bundle=False)


def _read_info_hash(url: str, *, require_whole_bundle: bool) -> bytes:
    error = "需要一条只含一个 BTIH 标识的标准磁力链接，不支持替代来源或指定文件范围。"
    if not isinstance(url, str) or len(url) > 8192:
        raise ValueError(error)
    try:
        loc = urlsplit(url)
        params = parse_qsl(loc.query, keep_blank_values=True, max_num_fields=128)
    except ValueError:
        raise ValueError(error) from None
    topics = [v for k, v in params if k.lower() == "xt"]
    if (loc.scheme != "magnet" or loc.netloc or loc.path or loc.fragment or len(topics) != 1
            or (require_whole_bundle and any(k.lower() not in {"xt", "tr", "dn", "xl"} for k, _ in params))):
        raise ValueError(error)
    prefix = "urn:btih:"
    value = topics[0][len(prefix):]
    if not topics[0].lower().startswith(prefix):
        raise ValueError(error)
    if re.fullmatch(r"[a-fA-F0-9]{40}", value):
        return bytes.fromhex(value)
    if re.fullmatch(r"[a-zA-Z2-7]{32}", value):
        return base64.b32decode(value, casefold=True)
    raise ValueError(error)


def _segment(value: BValue | None) -> str:
    if not isinstance(value, bytes) or not 1 <= len(value) <= 255:
        raise ValueError(_UNSAFE_PATH)
    try:
        name = value.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(_UNSAFE_PATH) from None
    if (name in {".", ".."} or name != name.strip() or name.endswith(".")
            or any(c in '/\\:<>"|?*' or unicodedata.category(c).startswith("C") for c in name)):
        raise ValueError(_UNSAFE_PATH)
    return name


def _length(value: BValue | None) -> int:
    if not isinstance(value, int) or not 0 < value <= _MAX_LENGTH:
        raise ValueError(_INVALID)
    return value


def _regular(item: dict[bytes, BValue]) -> None:
    # BEP 47 symlinks, padding and executable attributes are not media.
    if item.get(b"attr", b"") != b"" or b"symlink path" in item:
        raise ValueError(_UNSAFE_PATH)


def _file_entries(info: dict[bytes, BValue], name: str) -> list[tuple[tuple[str, ...], int]]:
    files = info.get(b"files")
    if files is None:
        return [((name,), _length(info.get(b"length")))]
    if b"length" in info or not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES:
        raise ValueError(_INVALID)
    entries = []
    paths: set[tuple[str, ...]] = set()
    directories: set[tuple[str, ...]] = set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError(_INVALID)
        _regular(item)
        parts = item.get(b"path")
        if (not isinstance(parts, list) or not 1 <= len(parts) <= 24
                or item.get(b"path.utf-8", parts) != parts):
            raise ValueError(_UNSAFE_PATH)
        path = (name, *(_segment(part) for part in parts))
        key = tuple(unicodedata.normalize("NFC", part).casefold() for part in path)
        parents = {key[:i] for i in range(1, len(key))}
        if (len("/".join(path).encode()) > 2048 or key in paths or key in directories
                or parents & paths):
            raise ValueError(_UNSAFE_PATH)
        paths.add(key)
        directories.update(parents)
        entries.append((path, _length(item.get(b"length"))))
    return entries


def _release_tokens(stem: str) -> tuple[str, ...]:
    return tuple(token for token in _RELEASE_SEPARATORS.split(unicodedata.normalize("NFC", stem).casefold())
                 if token)


def _feature(entries: list[tuple[tuple[str, ...], int]]) -> tuple[str, int]:
    mains = []
    sample_names = []
    sample_bytes = other_bytes = 0
    for parts, size in entries:
        file = PurePosixPath(parts[-1])
        suffix = file.suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            # A folder or an explicit token, never a substring in the work title.
            tokens = _release_tokens(file.stem)
            sample = any(p.casefold() in {"sample", "samples"} for p in parts[:-1]) or "sample" in tokens
            if sample:
                sample_names.append(tuple(token for token in tokens if token != "sample"))
                sample_bytes += size
            else:
                mains.append(("/".join(parts), size))
        elif suffix in {".nfo", ".txt", ".url", ".srt", ".ass", ".vtt", ".sub"}:
            other_bytes += size
        else:
            raise ValueError(_UNSUPPORTED)
    if len(mains) != 1 or mains[0][1] == 0:
        raise ValueError(_UNSUPPORTED)
    # File size and a "Sample" directory do not prove that a second video is
    # an excerpt of this release. In particular they cannot override a
    # different work/episode declared in its own basename.
    main_name = _release_tokens(PurePosixPath(mains[0][0]).stem)
    if (any(sample_name != main_name for sample_name in sample_names)
            or sample_bytes > min(_MAX_SAMPLE_BYTES, mains[0][1] // 4)
            or other_bytes > _MAX_OTHER_BYTES):
        raise ValueError(_UNSUPPORTED)
    return mains[0]


def verify_torrent_manifest(url: str, encoded: str) -> TorrentEvidence:
    evidence, _, _ = _verified_torrent_info(url, encoded)
    return evidence


def verified_cacheable_torrent(url: str, encoded: str) -> tuple[bytes, str]:
    """Keep only original hash-bound bytes, not tracker URLs, comments or extension credentials."""
    evidence, info_bytes, info = _verified_torrent_info(url, encoded)
    if set(info) - {b"name", b"name.utf-8", b"piece length", b"pieces", b"length", b"files", b"private"}:
        raise ValueError(_INVALID)
    if info.get(b"private", 0) not in (0, 1):
        raise ValueError(_INVALID)
    files = info.get(b"files", [])
    if not isinstance(files, list) or any(not isinstance(f, dict) or set(f) - {b"path", b"path.utf-8", b"length"}
                                         for f in files):
        raise ValueError(_INVALID)
    return b"d4:info" + info_bytes + b"e", evidence.fingerprint


def _verified_torrent_info(url: str, encoded: str) -> tuple[TorrentEvidence, bytes, dict[bytes, BValue]]:
    expected = magnet_info_hash(url)
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= MAX_TORRENT_BASE64:
        raise ValueError(_INVALID)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError(_INVALID) from None
    if len(raw) > MAX_TORRENT_BYTES:
        raise ValueError(_INVALID)
    reader = _Reader(raw)
    doc = reader.read()
    if not isinstance(doc, dict) or reader.pos != len(raw) or reader.info_span is None:
        raise ValueError(_INVALID)
    info = doc[b"info"]
    info_bytes = raw[slice(*reader.info_span)]
    if hashlib.sha1(info_bytes, usedforsecurity=False).digest() != expected:
        raise ValueError("种子文件与磁力链接不是同一份资源，请核对后再试。")
    if not isinstance(info, dict) or b"meta version" in info or b"file tree" in info:
        raise ValueError("仅支持 BTIH v1 种子清单。")
    _regular(info)
    if info.get(b"name.utf-8", info.get(b"name")) != info.get(b"name"):
        raise ValueError(_UNSAFE_PATH)
    name = _segment(info.get(b"name"))
    entries = _file_entries(info, name)
    total = sum(size for _, size in entries)
    # Some magnet clients consume xl as a byte-length hint. Never authorize an
    # original link with a conflicting hint and display the manifest total as if
    # that were also the requested scope.
    sizes = [v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True, max_num_fields=128)
             if k.lower() == "xl"]
    if sizes and sizes != [str(total)]:
        raise ValueError("磁力链接的大小与种子清单不一致，未登记下载。")
    piece = info.get(b"piece length")
    pieces = info.get(b"pieces")
    if (not 0 < total <= _MAX_LENGTH or not isinstance(piece, int) or not 1 <= piece <= 128 << 20
            or not isinstance(pieces, bytes) or len(pieces) != 20 * ((total + piece - 1) // piece)):
        raise ValueError(_INVALID)
    path, size = _feature(entries)
    evidence = TorrentEvidence(expected.hex(), name, path, size, len(entries), total,
                          hashlib.sha256(info_bytes).hexdigest(), digest(sorted(("/".join(parts), n) for parts, n in entries)))
    return evidence, info_bytes, info

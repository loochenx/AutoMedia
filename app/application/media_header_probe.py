"""Bounded media probe. Accept a header from a trusted account reader, never a URL."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import asyncio
import json
import sqlite3
import subprocess
from urllib.parse import urlsplit

import httpx

from app.application.verified_media_specs import (
    Tracks,
    current_fingerprint,
    record_inspected_tracks,
)


MAX_HEADER_BYTES = 1024 * 1024
PROBE_SECONDS = 5


async def strict_range_prefix(
    client: httpx.AsyncClient,
    url: str,
    *,
    provider_hosts: frozenset[str],
    user_agent: str,
    expected_size: int,
    limit: int,
) -> bytes:
    """Fetch only the exact byte window from a deployment-pinned provider host."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or host not in provider_hosts
            or parsed.port not in (443, None)
            or parsed.username
            or parsed.password
            or parsed.fragment
            or not user_agent
            or not 0 < limit <= MAX_HEADER_BYTES
            or expected_size <= limit
        ):
            raise ValueError
    except ValueError:
        raise ValueError("受限探测地址或范围不可用") from None
    # The caller only supplies a downurl resolved by the verified 115 account.
    # Never send its authorization cookie to the download host.
    request = httpx.Request(
        "GET",
        url,
        headers={
            "Range": f"bytes=0-{limit - 1}",
            "Accept-Encoding": "identity",
            "User-Agent": user_agent,
        },
    )
    response = await client.send(request, stream=True, follow_redirects=False, auth=None)
    try:
        length = response.headers.get("content-length")
        if (
            response.status_code != 206
            or response.headers.get("content-range") != f"bytes 0-{limit - 1}/{expected_size}"
            or (length is not None and length != str(limit))
            or response.headers.get("content-encoding", "identity").lower() != "identity"
        ):
            raise ValueError("提供方没有返回已核验的字节范围")
        header = bytearray()
        async for chunk in response.aiter_raw():
            if len(header) + len(chunk) > limit:
                raise ValueError("媒体文件头超过预算")
            header.extend(chunk)
        if len(header) != limit:
            raise ValueError("媒体文件头不完整")
        return bytes(header)
    finally:
        await response.aclose()


def _container(header: bytes) -> str:
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"
    if header[4:8] == b"ftyp":
        return "mov"
    raise ValueError("仅核对受支持的 MP4 或 MKV 文件头")


def _inspect(header: bytes) -> dict:
    if not 0 < len(header) <= MAX_HEADER_BYTES:
        raise ValueError("探测数据超过文件头预算")
    container = _container(header)
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-max_alloc",
            "8388608",
            "-protocol_whitelist",
            "pipe",
            "-f",
            container,
            "-probesize",
            str(MAX_HEADER_BYTES),
            "-analyzeduration",
            "1000000",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,pix_fmt,bits_per_raw_sample,color_transfer,color_primaries"
            # Request only stream side data. The generic side_data selector
            # also decodes frames and emits invalid JSON on ffprobe 4.4.
            ":stream_disposition=attached_pic:stream_side_data_list",
            "-of",
            "json",
            "-i",
            "pipe:0",
        ],
        input=header,
        stdin=None,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=PROBE_SECONDS,
        check=False,
    )
    if proc.returncode or len(proc.stdout) > 128 * 1024:
        raise ValueError("无法在预算内核对轨道")
    parsed = json.loads(proc.stdout)
    if not isinstance(parsed, dict):
        raise ValueError("无法核对轨道")
    return parsed


async def inspect_exact_header(
    conn: sqlite3.Connection,
    file_id: str,
    read_prefix: Callable[[int], Awaitable[bytes]],
    verify_live: Callable[[str], Awaitable[bool]],
) -> Tracks | None:
    """Worker seam, not an HTTP endpoint. Reader must use the pinned account/file.

    A caller that cannot guarantee a byte-range read and fresh cloud file
    identity must not provide a reader. An unavailable format, timeout, or
    changed asset yields no evidence and cannot authorize any operation.
    """
    if conn.in_transaction:
        raise ValueError("不能在写事务内探测媒体")
    fingerprint = current_fingerprint(conn, file_id)
    if fingerprint is None:
        return None
    file = conn.execute("SELECT size FROM cloud_file WHERE id=?", (file_id,)).fetchone()
    if file is None or file["size"] <= MAX_HEADER_BYTES:
        return None  # Do not fetch an entire file, even a short one.
    try:
        if not await asyncio.wait_for(verify_live(fingerprint), timeout=PROBE_SECONDS):
            return None
        header = await asyncio.wait_for(read_prefix(MAX_HEADER_BYTES), timeout=PROBE_SECONDS)
        if len(header) != MAX_HEADER_BYTES:
            return None
        payload = await asyncio.to_thread(_inspect, header)
        if not await asyncio.wait_for(verify_live(fingerprint), timeout=PROBE_SECONDS):
            return None
        return record_inspected_tracks(conn, file_id, fingerprint, payload)
    except (ValueError, OSError, TimeoutError, subprocess.SubprocessError):
        return None

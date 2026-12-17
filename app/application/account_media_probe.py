"""Opt-in media-track probe using the same account and read coordinator as acquisition."""

from __future__ import annotations

import os
from pathlib import PurePosixPath
import re
from typing import Any, Callable

import httpx

from app.application import media_header_probe
from app.application.transfer_recovery import verify_source
from app.application.verified_media_specs import Tracks, current_fingerprint, existing_inspection
from app.services.pan115 import get_httpx_client


def configured_hosts() -> frozenset[str]:
    """An isolated deployment must explicitly pin exact HTTPS data hosts."""
    raw = os.getenv("AUTOMEDIA_MEDIA_HEADER_HOSTS", "")
    hosts = {value.strip().lower() for value in raw.split(",") if value.strip()}
    if len(hosts) > 12 or any(
        not re.fullmatch(
            r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
        )
        for host in hosts
    ):
        return frozenset()
    return frozenset(hosts)


async def inspect_cloud_file(engine: Any, file_id: str, *, checkpoint: Callable[[], None] = lambda: None) -> Tracks | None:
    checkpoint()
    if (
        os.getenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES") != "1"
        or os.getenv("AUTOMEDIA_PAUSE_UPGRADES") == "1"
    ):
        return None
    hosts = configured_hosts()
    if not hosts:
        return None
    conn = engine.conn
    scope = conn.execute(
        """SELECT f.drive_id,f.fid,f.path,f.size,f.pickcode FROM cloud_file f
           WHERE f.id=? AND f.state IN ('candidate','delivered')""",
        (file_id,),
    ).fetchone()
    if not scope:
        return None
    previous = existing_inspection(conn, file_id)
    if previous is not None:
        return previous
    _, account = engine.drive(scope["drive_id"])
    if account.instance_id != scope["drive_id"]:
        raise ValueError("探测账号与文件绑定不一致")
    fixed = current_fingerprint(conn, file_id)
    if not fixed:
        return None
    proof = dict(
        id=scope["fid"],
        path=scope["path"],
        name=PurePosixPath(scope["path"]).name,
        size=scope["size"],
        pickcode=scope["pickcode"],
    )

    async def verify(fingerprint: str) -> bool:
        checkpoint()
        if fingerprint != fixed or current_fingerprint(conn, file_id) != fixed:
            return False
        await verify_source(account, proof)
        checkpoint()
        return current_fingerprint(conn, file_id) == fixed

    async def read_prefix(limit: int) -> bytes:
        checkpoint()
        if current_fingerprint(conn, file_id) != fixed:
            raise ValueError("探测前文件已变化")
        agent = account.user_agent
        url = await account.direct_link(scope["pickcode"], scope["path"], user_agent=agent)
        checkpoint()

        async def operation() -> bytes:
            checkpoint()
            try:
                async with get_httpx_client(None, direct=True) as direct:
                    return await media_header_probe.strict_range_prefix(
                        direct,
                        url,
                        provider_hosts=hosts,
                        user_agent=agent,
                        expected_size=scope["size"],
                        limit=limit,
                    )
            except httpx.HTTPError:
                # Do not retry a signed body read, and do not leak the signed URL.
                raise ValueError("文件头暂不可读取") from None

        return await account.guard.execute(
            operation,
            kind="read",
            priority=40,
            bypass_cache=True,
            authenticated=False,
        )

    try:
        return await media_header_probe.inspect_exact_header(conn, file_id, read_prefix, verify)
    except RuntimeError:
        return None

"""One-shot cloud directory creation with fresh observation before using a CID."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

import httpx

from app.application.acquisition import stamp
from app.repositories import write_transaction
from app.services.pan115 import (
    Pan115DirectoryError,
    Pan115DirectoryAlreadyExistsError,
    Pan115DirectoryPendingError,
    Pan115DirectoryResponseError,
    Pan115WashParentOverflowError,
)
from app.services.wash_request_fence import strict_selection


async def _resolve_exact_child(client: Any, parent: str, cid: str, child: str) -> str | None:
    if await client._get_dir_id(parent, fresh=True) != cid:
        raise Pan115DirectoryError("上级目录绑定已变化")
    try:
        resolved = await client._get_dir_id(child, fresh=True)
    except FileNotFoundError:
        return None
    if not resolved or resolved == "0" or resolved == cid:
        raise Pan115DirectoryError("目录 CID 与上级绑定冲突")
    return resolved


async def _child(client: Any, parent: str, cid: str, name: str) -> str | None:
    if strict_selection() and (parent == "/" or cid == "0"):
        return await _resolve_exact_child(client, parent, cid, str(PurePosixPath(parent) / name))
    if await client._get_dir_id(parent, fresh=True) != cid:
        raise Pan115DirectoryError("上级目录绑定已变化")
    try:
        rows = await client.list_bound_directory(parent, cid, max_items=2000)
    except Pan115WashParentOverflowError:
        if not strict_selection():
            raise
        return await _resolve_exact_child(client, parent, cid, str(PurePosixPath(parent) / name))
    if len(rows) >= 2000:
        raise Pan115DirectoryError("上级目录清单达核对上限")
    same = [row for row in rows if row.name.casefold() == name.casefold()]
    if (
        len(same) > 1
        or same
        and (
            same[0].name != name
            or not same[0].is_directory
            or same[0].parent_id != cid
            or not same[0].id
            or same[0].id == "0"
            or same[0].path != str(PurePosixPath(parent) / name)
        )
    ):
        raise Pan115DirectoryError("目录名存在冲突")
    return same[0].id if same else None


async def ensure_bound_directory(
    conn: sqlite3.Connection,
    client: Any,
    drive: str,
    path: str,
    before_create: Callable[[], None] = lambda: None,
) -> str:
    """No mutation is repeated after an ambiguous mkdir, even across callers."""
    target = PurePosixPath(path)
    if (
        conn.in_transaction
        or not target.is_absolute()
        or path.startswith("//")
        or str(target) != path
        or ".." in target.parts
        or "\\" in path
        or "\x00" in path
        or "根目录" in target.parts
        or not path
        or getattr(client, "instance_id", None) != drive
    ):
        raise ValueError("目录路径或账号绑定无效")
    if path == "/":
        return "0"
    parent, cid = "/", "0"
    for name in target.parts[1:]:
        child = str(PurePosixPath(parent) / name)
        record = conn.execute(
            "SELECT * FROM cloud_directory_intent WHERE drive_id=? AND path=?",
            (drive, child),
        ).fetchone()
        if record is not None and record["parent_cid"] != cid:
            raise Pan115DirectoryError("已记录目录的上级绑定变化")
        try:
            found = await client._get_dir_id(child, fresh=True)
        except FileNotFoundError:
            found = None
        if found == "0":
            raise Pan115DirectoryError("非根目录返回了根 CID")
        if record is None and found is not None:
            parent, cid = child, found
            continue
        observed = await _child(client, parent, cid, name)
        if observed and found != observed:
            # A pathname lookup can lag an already visible parent listing.
            # The latter identifies the existing child; do not create again.
            if found is not None:
                raise Pan115DirectoryError("目录 CID 与上级清单冲突")
        persisted = None
        if record is None and not observed:
            with write_transaction(conn):
                before_create()
                persisted = conn.execute(
                    """INSERT INTO cloud_directory_intent VALUES(?,?,?,NULL,?,NULL)
                       ON CONFLICT(drive_id,path) DO NOTHING""",
                    (drive, child, cid, stamp()),
                ).rowcount
            if persisted:
                try:
                    before_create()
                    await client.mkdir(cid, name)
                except Pan115DirectoryAlreadyExistsError:
                    pass  # Fresh parent listing determines its identity.
                except (TimeoutError, httpx.TransportError, Pan115DirectoryResponseError):
                    raise Pan115DirectoryPendingError() from None
                observed = await _child(client, parent, cid, name)
        if not observed:
            raise Pan115DirectoryPendingError()
        with write_transaction(conn):
            frozen = conn.execute(
                "SELECT parent_cid,cid FROM cloud_directory_intent WHERE drive_id=? AND path=?",
                (drive, child),
            ).fetchone()
            if frozen:
                if frozen["parent_cid"] != cid or frozen["cid"] not in (None, observed):
                    raise Pan115DirectoryError("已核对目录绑定发生变化")
                conn.execute(
                    """UPDATE cloud_directory_intent SET cid=?,verified_at=?
                       WHERE drive_id=? AND path=? AND cid IS NULL""",
                    (observed, stamp(), drive, child),
                )
        parent, cid = child, observed
    return cid

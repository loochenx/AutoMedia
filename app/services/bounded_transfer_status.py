"""Parse just one small 115 status page. No file/URL, message or raw row leaves here."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable
import hashlib
import re

from app.services.pan115 import (
    Pan115Client,
    _offline_output_status,
    _parse_provider_timestamp,
    _nonnegative_provider_int,
)

LIMIT = 20
REF = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def account_key(cookie: object) -> str | None:
    """Only a single recognised account component is usable; never persist the cookie."""
    if not isinstance(cookie, str):
        return None
    uids = [
        part.partition("=")[2]
        for part in cookie.split(";")
        if part.strip().partition("=")[0] == "UID"
    ]
    if len(uids) != 1:
        return None
    m = re.fullmatch(r"([1-9][0-9]{0,19})(?:_[A-Za-z0-9_.:-]{1,128})?", uids[0].strip())
    return hashlib.sha256(("115-account:" + m[1]).encode()).hexdigest() if m else None


@dataclass(frozen=True)
class Match:
    kind: str
    ref: str
    source: str
    cid: str
    submitted: str


def _values(rows: list[dict], fields: tuple[str, ...]) -> set[str]:
    return {
        str(r[k]).strip()
        for r in rows
        for k in fields
        if r.get(k) not in (None, "") and type(r[k]) in (int, str)
    }


def _state(rows: list[dict], offline: bool) -> str:
    tokens = _values(
        rows,
        ("status", "state", "task_state", "taskState", "receive_state", "receiveState", "result"),
    )
    share = {
        "1": "processing",
        "2": "completed",
        "3": "failed",
        "4": "failed",
        "pending": "processing",
        "processing": "processing",
        "running": "processing",
        "queued": "processing",
        "completed": "completed",
        "success": "completed",
        "failed": "failed",
        "已完成": "completed",
        "进行中": "processing",
        "失败": "failed",
        "完成": "completed",
    }
    states = {
        (_offline_output_status(t)[0] if offline else share.get(t.lower(), "unconfirmed"))
        for t in tokens
    }
    states = {"processing" if s == "pending" else s for s in states}
    if len(states) == 1:
        value = states.pop()
        if value in ("processing", "completed", "failed"):
            return value
    return "unconfirmed"


def page_result(payload: Any, expected: Match) -> str:
    unknown = "unconfirmed"
    if (
        not isinstance(payload, dict)
        or type(payload.get("state")) not in (bool, int)
        or payload["state"] != 1
    ):
        return unknown
    offline = expected.kind != "share"
    data = payload.get("data")
    envelope = data if isinstance(data, dict) else {}
    for wrapper in (payload, envelope):
        if any(
            wrapper.get(k) not in (None, "", 0, "0", False)
            for k in ("errno", "errNo", "error", "errcode")
        ) or (
            "success" in wrapper
            and (type(wrapper["success"]) not in (bool, int) or wrapper["success"] != 1)
        ):
            return unknown
    if offline:
        rows = payload.get("tasks")
        if _nonnegative_provider_int(payload.get("page")) != 1:
            return unknown
        page_count = _nonnegative_provider_int(payload.get("page_count"))
        if "page_count" in payload and not page_count:
            return unknown
        complete = page_count == 1
    else:
        if any(_nonnegative_provider_int(e.get("offset", 0)) != 0 for e in (payload, envelope)):
            return unknown
        rows = (
            payload.get("data")
            if isinstance(payload.get("data"), list)
            else envelope.get("list", envelope.get("items"))
        )
        counts = [
            _nonnegative_provider_int(e[k])
            for e in (payload, envelope)
            for k in ("count", "total", "total_count")
            if k in e
        ]
        if counts and (
            not isinstance(rows, list)
            or any(v is None or v < len(rows) for v in counts)
            or len(set(counts)) != 1
        ):
            return unknown
        complete = bool(counts) and isinstance(rows, list) and counts[0] == len(rows)
    if not isinstance(rows, list) or len(rows) > LIMIT:
        return unknown
    # Without an immutable provider task id a partial page cannot establish uniqueness.
    if not expected.ref and not complete:
        return unknown
    original = _parse_provider_timestamp(expected.submitted)
    if original is None:
        return unknown
    matches = []
    for row in rows:
        if not isinstance(row, dict) or not row:
            return unknown
        values = [row] + ([row["data"]] if isinstance(row.get("data"), dict) else [])
        ids = _values(
            values,
            ("task_id", "taskId", "offline_id", "offlineId", "id")
            if offline
            else (
                "id",
                "receive_id",
                "receiveId",
                "record_id",
                "recordId",
                "task_id",
                "taskId",
                "rid",
            ),
        )
        sources = _values(
            values, ("info_hash", "infoHash", "hash") if offline else ("share_code", "shareCode")
        )
        if offline:
            sources = {s.lower() for s in sources}
        if expected.ref:
            # Some offline ACKs refer to the source hash, not a provider-generated task id.
            source_ref = offline and expected.ref.lower() == expected.source
            if not source_ref and not ids and sources == {expected.source}:
                return unknown
            if (not source_ref and expected.ref not in ids) or (
                source_ref and expected.source not in sources
            ):
                continue
            if (not source_ref and len(ids) != 1) or (source_ref and not complete):
                return unknown
        elif not sources:
            return unknown
        elif expected.source not in sources:
            continue
        if sources != {expected.source}:
            return unknown
        if not expected.ref and len(ids) != 1:
            return unknown
        targets = _values(
            values,
            ("wp_path_id", "save_path_id", "target_cid", "targetCid")
            if offline
            else ("target_cid", "targetCid", "cid", "parent_id", "parentId"),
        )
        times = _values(
            values,
            (
                "created_at",
                "createdAt",
                "create_time",
                "createTime",
                "add_time",
                "receive_time",
                "receiveTime",
            ),
        )
        instants = {_parse_provider_timestamp(t) for t in times}
        if targets != {expected.cid} or len(instants) != 1 or None in instants:
            return unknown
        created = instants.pop()
        if not created or abs((original - created).total_seconds()) > 300:
            return unknown
        matches.append(_state(values, offline))
    return matches[0] if len(matches) == 1 else unknown


async def observe(client: Pan115Client, match: Match, authorize: Callable[[], None]) -> str:
    if match.kind == "share":
        url, params = (
            "https://webapi.115.com/history/receive_list",
            {"offset": "0", "limit": str(LIMIT)},
        )
    elif match.kind in ("magnet", "ed2k"):
        url, params = (
            "https://clouddownload.115.com/",
            {"ac": "task_lists", "page": "1", "page_size": str(LIMIT)},
        )
    else:
        return "unconfirmed"
    response = await client._request(
        "GET",
        url,
        params=params,
        headers=client._browser_headers(),
        kind="observation",
        priority=40,
        bypass_cache=True,
        authorize_send=authorize,
        follow_redirects=False,
        timeout=12.0,
    )
    if response.status_code != 200 or len(response.content) > 262144:
        return "unconfirmed"
    try:
        return page_result(response.json(), match)
    except (ValueError, TypeError, RecursionError):
        return "unconfirmed"

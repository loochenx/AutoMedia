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
    status_keys = {
        "status",
        "state",
        "taskstate",
        "receivestate",
        "result",
        "statustext",
        "taskstatus",
        "receivestatus",
        "statusdescription",
        "statusdesc",
    }
    tokens = set()
    for row in rows:
        for key, value in row.items():
            if str(key).replace("_", "").lower() not in status_keys or value in (None, ""):
                continue
            if type(value) not in (int, str):
                return "unconfirmed"
            tokens.add(str(value).strip())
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


def stable_ref(ref: str, source: str) -> bool:
    # A share code or magnet/eD2k content hash identifies the source, not the operation.
    return bool(REF.fullmatch(ref)) and ref.lower() != source.lower()


def _envelope_ok(row: dict, *, wrapper: bool) -> bool:
    """Reject contradictions at every parsed level, even when an old result row looks successful."""
    for key, value in row.items():
        name = str(key).replace("_", "").lower()
        if name in {"error", "errno", "errcode", "errorcode", "errormsg", "errormessage"} or (
            wrapper and name in {"code", "err"}
        ):
            if value is not None and not (
                (type(value) is int and value == 0)
                or (type(value) is str and value in ("", "0"))
                or value is False
            ):
                return False
        elif name in {"success", "ok", "issuccess"} or (wrapper and name == "state"):
            if type(value) not in (bool, int) or value != 1:
                return False
        elif not wrapper and name in {"state", "status", "result"} and value is False:
            return False
        elif (
            wrapper
            and name in {"msg", "message", "detail", "description"}
            and value not in (None, "")
        ):
            if type(value) is not str or value.strip().lower() not in {
                "ok",
                "success",
                "succeeded",
                "成功",
                "操作成功",
                "请求成功",
            }:
                return False
        elif wrapper and name in {"status", "result"} and value not in (None, ""):
            if type(value) not in (bool, int, str) or str(value).strip().lower() not in (
                "true",
                "1",
                "ok",
                "success",
                "200",
            ):
                return False
    return True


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
    if not stable_ref(expected.ref, expected.source) or not all(
        _envelope_ok(x, wrapper=True) for x in (payload, envelope)
    ):
        return unknown
    if offline:
        rows = payload.get("tasks")
        if _nonnegative_provider_int(payload.get("page")) != 1:
            return unknown
        page_count = _nonnegative_provider_int(payload.get("page_count"))
        if "page_count" in payload and not page_count:
            return unknown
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
    if not isinstance(rows, list) or len(rows) > LIMIT:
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
        if not ids and sources == {expected.source}:
            return unknown
        if expected.ref not in ids:
            continue
        if (
            ids != {expected.ref}
            or sources != {expected.source}
            or not all(_envelope_ok(x, wrapper=False) for x in values)
        ):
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
    if not stable_ref(match.ref, match.source):
        return "unconfirmed"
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

import asyncio
import httpx
import json
import logging
import re
import sqlite3
import hashlib
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Callable, List, Dict, Any, Optional, Sequence, Tuple
from urllib.parse import parse_qs
from app.domain import download_link_hash, safe_urlsplit
from app.retry_after import bounded_seconds, not_before
from app.services import pan115_cipher
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115GuardRegistry,
    Pan115PermanentError,
    Pan115TransientError,
    safe_error_text,
)

logger = logging.getLogger("pan115")

# Direct links are resolved per playback request and stay valid for hours, so a
# short cache absorbs the probe-then-play burst every player makes.  It cannot
# live in the request guard's response cache: each request carries a one-time
# session key, and a replayed response would decode to nothing.
_DIRECT_LINK_TTL_SECONDS = 60.0
_direct_links: Dict[Tuple[str, str, str], Tuple[float, str]] = {}


def _cached_direct_link(instance_id: str, pickcode: str, agent: str) -> Optional[str]:
    entry = _direct_links.get((instance_id, pickcode, agent))
    if not entry:
        return None
    expires_at, url = entry
    if expires_at <= time.monotonic():
        _direct_links.pop((instance_id, pickcode, agent), None)
        return None
    return url


def _store_direct_link(instance_id: str, pickcode: str, agent: str, url: str) -> None:
    now = time.monotonic()
    for cached_key, (expires_at, _url) in list(_direct_links.items()):
        if expires_at <= now:
            _direct_links.pop(cached_key, None)
    _direct_links[(instance_id, pickcode, agent)] = (now + _DIRECT_LINK_TTL_SECONDS, url)


class Pan115ShareInvalidError(RuntimeError):
    """The selected share cannot be accepted and must not enter transfer polling."""

    def __init__(self, message: str, code: str = "share_expired", *, receive_rejected: bool = False):
        self.receive_rejected = receive_rejected
        super().__init__(message)
        self.code = code


class Pan115AccessCodeError(RuntimeError):
    """The share exists but this particular origin supplied a wrong access code."""

    def __init__(self, message: str, *, receive_rejected: bool = False):
        self.receive_rejected = receive_rejected
        super().__init__(message)


class Pan115ShareUncertainError(RuntimeError):
    """115 rejected a share request without an authoritative invalid state."""


class Pan115ShareReceiveRejectedError(Pan115ShareUncertainError):
    """The receive API rejected the request, but did not invalidate the share."""

    def __init__(self, message: str, provider_code: Optional[str] = None):
        super().__init__(message)
        self.provider_code = provider_code


class Pan115ShareNotReceivableError(Pan115ShareUncertainError):
    """115 still serves the share tree, but refuses to receive anything from it.

    This is not an invalid share: ``share/snap`` keeps answering with the full
    listing, so no read-only check can disprove it, and 115 never says the
    share is gone.  It stays recoverable — but it is stable enough that trying
    it again ahead of a source nobody has tried yet only spends write quota.
    """

    code = "share_not_receivable"

    def __init__(self, message: str, provider_code: Optional[str] = None):
        super().__init__(message)
        self.provider_code = provider_code


# 115 说「文件不存在或已删除」时用的那几种措辞。这是一句终局的话：同一个
# pickcode 再问一百次也是同一个答案，所以它要和「暂时取不到链接」分开——
# 前者该让播放器停下来换片源，后者值得等一会儿再点一次。
FILE_GONE_TOKENS = ("不存在", "已删除", "已被删除", "回收站")


def _file_is_gone(message: str) -> bool:
    return any(token in message for token in FILE_GONE_TOKENS)


class Pan115FileGoneError(Pan115PermanentError):
    """115 明确说这个文件没了。"""

    def __init__(self, detail: str = "文件在 115 上不存在或已被删除"):
        super().__init__(
            detail,
            status_code=404,
            endpoint="proapi.115.com/app/chrome/downurl",
            code="file_gone",
        )


class Pan115DirectLinkError(Pan115TransientError):
    """取直链这一趟没成，但 115 没说文件没了——等一会儿再来是有意义的。"""

    code = "direct_link_unavailable"

    def __init__(self, detail: str):
        super().__init__(
            detail, endpoint="proapi.115.com/app/chrome/downurl",
        )


class Pan115DirectoryError(RuntimeError):
    """A safe, stable directory-operation error for task events and logs."""

    code = "directory_check_unconfirmed"

    def __init__(self, detail: str):
        super().__init__(detail)


class Pan115DirectoryPendingError(Pan115DirectoryError):
    """An existing mkdir intent is observation-only until fresh membership confirms it."""

    code = "directory_creation_pending"

    def __init__(self):
        super().__init__("原目录请求待核对，未再次创建")


class Pan115DirectoryResponseError(Pan115DirectoryError):
    """115 accepted a directory lookup but did not expose a usable directory ID."""

    code = "directory_response_invalid"

    def __init__(self):
        super().__init__("115 目录响应格式异常")


class Pan115DirectoryAlreadyExistsError(Pan115DirectoryError):
    """A concurrent directory creation may have won; callers must re-read it."""

    code = "directory_already_exists"

    def __init__(self):
        super().__init__("115 返回目录已存在")


class Pan115WashParentOverflowError(Pan115DirectoryError):
    """A parent directory exceeds the bounded strict wash listing window."""

    code = "directory_parent_overflow"

    def __init__(self, detail: str = "上级目录条目超过单页核对上限"):
        super().__init__(detail)


PERMANENT_SHARE_CODES = {
    "share_expired": "share_expired",
    "expired": "share_expired",
    "share_cancelled": "share_cancelled",
    "share_canceled": "share_cancelled",
    "cancelled": "share_cancelled",
    "canceled": "share_cancelled",
}
PERMANENT_SHARE_MESSAGES = {
    "分享已失效": "share_expired",
    "该分享已失效": "share_expired",
    "分享链接已失效": "share_expired",
    "分享已过期": "share_expired",
    "该分享已过期": "share_expired",
    "分享已取消": "share_cancelled",
    "该分享已取消": "share_cancelled",
}
DUPLICATE_SHARE_ERRNOS = {"4100024"}
RECEIVE_REJECTED_ERRNOS = {"4200045"}
# 115 answers "can this be browsed" and "can this be received" from two
# different endpoints, and they disagree: share/snap keeps serving the whole
# tree for a share whose receive is refused with 4100018.  Observed against
# eight different shares, every call shape — one file id, several, a folder
# cid, with and without is_check — comes back the same, so it is a property
# of the share and not of the request.  Give it its own name: "未明确确认失效"
# reads as "we could not tell", and here we can.
NOT_RECEIVABLE_ERRNOS = {"4100018"}


def safe_share_response_code(payload: Dict[str, Any]) -> Optional[str]:
    """Return a small diagnostic code without retaining a provider response body."""

    for key in ("error_code", "errcode", "errno", "code"):
        value = str(payload.get(key) or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
            return value
    return None


# 115 answers a link it already holds with a business error rather than with
# the task it already has.  The error is not a rejection: the account cannot
# submit this link a second time *because the first one is still there*.
OFFLINE_DUPLICATE_CODES = {"10008"}
OFFLINE_DUPLICATE_TEXT = "任务已存在"

# 提交这一步就判死刑的码。10004 是链接本身不合法——生产上出现过一次，当时
# 被归进「可重新提交」，照着提示重试一轮之后 115 的回答一个字都没变。只收
# 确实见过的码：猜一个码的含义，比不认识它更危险。
OFFLINE_PERMANENT_CODES = {
    "10004": "链接格式不正确，或者 115 不接受这种链接",
}


class Pan115OfflineRejectedError(Pan115PermanentError):
    """115 在提交这一步就拒了这条离线链接，换多少次提交都一样。"""

    def __init__(self, message: str, provider_code: Optional[str] = None):
        super().__init__(message, status_code=400, code="offline_link_rejected")
        self.provider_code = provider_code


def _adopt_existing_offline_task(
    normalized: Dict[str, Any], url: str, code: Any, message: str,
) -> Optional[Dict[str, Any]]:
    """Turn "this task already exists" into the task that exists.

    Reporting a failed submission here is a dead end: every retry submits the
    same link and 115 answers the same way, so the episode can never leave the
    failed state by any route the user has.  The existing task is reachable
    instead -- 115 keys it by the link's info hash -- so it is adopted and
    polled like any other, and it reports its own progress, files or failure.

    A link with no hash (a plain http offline URL) is still adopted, without an
    id: the transfer then finds its files by watching the target directory,
    which is the same path a share with no receive id already takes.
    """

    duplicate = str(code or "").strip() in OFFLINE_DUPLICATE_CODES or (
        OFFLINE_DUPLICATE_TEXT in str(message or "")
    )
    if not duplicate:
        return None
    return {
        **normalized,
        "accepted": True,
        "state": "already_received",
        "terminal": False,
        "providerReceiveId": (
            normalized.get("providerReceiveId") or download_link_hash(url)
        ),
        "providerMessage": message,
    }


def _share_row_id(row: Dict[str, Any]) -> str:
    """The id a share row carries, whichever name this endpoint used for it."""
    value = (
        row.get("fid") or row.get("file_id") or row.get("fileId")
        or row.get("id") or row.get("cid")
    )
    return "" if value in (None, "") else str(value).strip()


def _share_row_is_directory(row: Dict[str, Any]) -> bool:
    """Whether a share row is a folder.

    ``share/snap`` marks a file by giving it a ``fid``; a folder has only its
    ``cid``.  Reading it the other way round -- looking for a folder flag --
    fails on the CDN host, which omits the flag entirely.
    """
    if row.get("fid") not in (None, ""):
        return False
    return row.get("cid") not in (None, "")


def _share_row_size(row: Dict[str, Any]) -> int:
    for key in ("s", "size", "file_size", "fileSize"):
        value = row.get(key)
        try:
            if value not in (None, ""):
                return max(0, int(float(value)))
        except (TypeError, ValueError):
            continue
    return 0


def _share_row_name(row: Dict[str, Any]) -> str:
    for key in ("n", "name", "file_name", "fileName"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def classify_share_failure(payload: Dict[str, Any]) -> str:
    """Classify only explicit 115 share states; ambiguous text stays recoverable."""
    for key in ("error_code", "errcode", "code", "errno"):
        raw = str(payload.get(key) or "").strip().lower()
        if raw in PERMANENT_SHARE_CODES:
            return PERMANENT_SHARE_CODES[raw]
    data: Dict[str, Any] = (
        payload["data"] if isinstance(payload.get("data"), dict) else {}
    )
    if payload.get("expired") is True or data.get("expired") is True:
        return "share_expired"
    if payload.get("cancelled") is True or data.get("cancelled") is True:
        return "share_cancelled"
    message = str(
        payload.get("error") or payload.get("message") or payload.get("msg") or ""
    ).strip()
    if message in PERMANENT_SHARE_MESSAGES:
        return PERMANENT_SHARE_MESSAGES[message]
    if message in {
        "提取码错误", "访问码错误", "密码错误", "请输入正确的访问码",
        # 缺访问码和填错访问码，对调用方是同一件事：这条链接现在用不了，
        # 得先把码补对。115 的 4100012 说的就是这句。
        "请输入访问码",
    }:
        return "access_code_invalid"
    return "share_unavailable_uncertain"


def share_failure_suffix(
    payload: Dict[str, Any], code: Optional[str] = None, *,
    quote_detail: bool = False,
) -> str:
    """「（错误码 4100012：请输入访问码）」——把 115 的原话接在错误码后面。

    光一个错误码，要人翻文档、比对代码、复现请求才知道是什么；115 的返回里
    本来就带着一句中文说明，把它扔掉等于丢掉唯一能一眼定位问题的东西。响应
    体本身不留存，只留这一句经过脱敏和截断的说明。
    """

    code = code or safe_share_response_code(payload)
    parts = [f"错误码 {code}"] if code else []
    detail = _provider_message([payload])
    if detail:
        # 这句话有时和 115 自己的行为对不上：4100018 说「链接已过期」，可同一刻
        # 分享还能整棵目录树地浏览。带上引号和署名，读的人才知道这是 115 的说法，
        # 不是这里的结论——照原样接在错误码后面，它读起来就成了我们的判断。
        parts.append(f"115 自称「{detail}」" if quote_detail else detail)
    separator = "，" if quote_detail else "："
    return f"（{separator.join(parts)}）" if parts else ""


def _parse_provider_timestamp(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.fromtimestamp(float(text), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _provider_row_timestamp(row: Dict[str, Any]) -> Optional[datetime]:
    for key in (
        "created_at", "createdAt", "create_time", "createTime", "receive_time",
        "receiveTime", "time", "timestamp", "updated_at", "updatedAt",
    ):
        parsed = _parse_provider_timestamp(row.get(key))
        if parsed is not None:
            return parsed
    return None


def _nonnegative_provider_int(value: Any) -> int | None:
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value)
    return None


def _provider_receive_state(row: Dict[str, Any]) -> str:
    values: List[str] = []
    for key in ("state", "status", "receive_state", "receiveState", "result"):
        if row.get(key) is True:
            # A boolean success flag without a terminal status means that the
            # request was accepted, not that files are already available.
            values.append("pending")
    for key in (
        "state", "status", "receive_state", "receiveState", "result",
        "status_text", "statusText",
    ):
        value = row.get(key)
        if value is not None:
            token = _provider_state_token(value)
            if token:
                values.append(token)
    text = " ".join(values)
    if any(token in text for token in ("fail", "error", "cancel", "expire", "失败", "取消", "过期")):
        return "failed"
    if any(token in text for token in ("success", "complete", "finish", "done", "成功", "完成")):
        return "completed"
    if any(token in text for token in ("pending", "process", "running", "queue", "等待", "进行")):
        return "pending"
    return "unknown"


class OfflineTaskReviewError(ValueError):
    """One scoped inspection ended without a verifiable output."""

    def __init__(self, message: str, status: str = "unknown", provider_status: str | None = None):
        super().__init__(message)
        self.status = status
        self.provider_status = provider_status


def _offline_output_status(raw: object) -> tuple[str, str | None]:
    # Offline tasks use a different numeric vocabulary from share reception.
    # Use only known codes; accepting arbitrary numeric/boolean values risks
    # treating an unconfirmed original receipt as a completed transfer.
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return "unknown", None
    value = str(raw).strip().lower()
    normalized = {"2": "completed", "11": "completed", "12": "pending", "9": "failed",
                  "completed": "completed", "pending": "pending", "running": "pending",
                  "failed": "failed", "完成": "completed", "下载中": "pending", "失败": "failed"}
    return normalized.get(value, "unknown"), value if value in normalized or (value.isascii() and value.isdigit() and len(value) <= 8) else None


def _provider_state_token(value: Any) -> str:
    """Normalize textual and common numeric receive states conservatively."""
    if isinstance(value, bool) or value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        numeric = int(value)
        # 115 receive history variants use small numeric states.  Keep the
        # mapping intentionally bounded; unknown values stay unknown instead
        # of being treated as success.
        return {
            1: "pending",
            2: "completed",
            3: "failed",
            4: "failed",
        }.get(numeric, "unknown")
    text = str(value).strip().lower()
    if text.isdigit():
        return _provider_state_token(int(text))
    return text


def _receive_history_ids(records: Sequence[Dict[str, Any]]) -> set[str]:
    """Retain conflicting aliases so a generic row ID cannot mask a different receipt."""
    return {
        str(record[key]).strip()
        for record in records
        for key in ("id", "receive_id", "receiveId", "record_id", "recordId", "task_id", "taskId", "rid")
        if record.get(key) not in (None, "")
    }


def _provider_nodes(payload: Any, max_depth: int = 3) -> List[Dict[str, Any]]:
    """Return bounded nested provider objects without retaining the payload."""
    nodes: List[Dict[str, Any]] = []
    queue: List[Tuple[Any, int]] = [(payload, 0)]
    seen: set[int] = set()
    while queue:
        value, depth = queue.pop(0)
        if not isinstance(value, (dict, list)) or depth > max_depth:
            continue
        marker = id(value)
        if marker in seen:
            continue
        seen.add(marker)
        if isinstance(value, dict):
            nodes.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    queue.append((child, depth + 1))
        else:
            for child in value:
                if isinstance(child, (dict, list)):
                    queue.append((child, depth + 1))
    return nodes


def _provider_value(nodes: Sequence[Dict[str, Any]], keys: Sequence[str]) -> Any:
    for node in nodes:
        for key in keys:
            if key in node and node[key] not in (None, ""):
                return node[key]
    return None


def _provider_file_refs(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract only safe file identity fields from a receive response."""
    refs: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for node in nodes:
        # Some receive endpoints return one file directly at the top level
        # instead of wrapping it in ``files``/``list``.  Treat that shape as
        # a file reference too; otherwise a terminal response can be
        # incorrectly downgraded to "completed but no files".
        candidates: List[Any] = []
        if any(
            node.get(key) not in (None, "")
            for key in (
                "fid", "file_id", "fileId", "fileID", "path", "file_path",
                "filePath", "name", "file_name", "fileName",
            )
        ):
            candidates.append(node)
        for key in ("files", "file", "items", "list", "file_list", "fileList"):
            value = node.get(key)
            if isinstance(value, list):
                candidates.extend(value)
            elif isinstance(value, dict):
                candidates.append(value)
        for item in candidates:
            if not isinstance(item, dict):
                continue
            file_id = (
                item.get("fid") or item.get("file_id") or item.get("fileId")
                or item.get("fileID") or item.get("id")
            )
            path = item.get("path") or item.get("file_path") or item.get("filePath")
            name = item.get("name") or item.get("n") or item.get("file_name") or item.get("fileName")
            if isinstance(path, (dict, list, tuple, set)):
                path = None
            if not file_id and not path:
                continue
            identity = str(file_id or path)
            if identity in seen:
                continue
            seen.add(identity)
            ref: Dict[str, Any] = {}
            if file_id is not None:
                ref["id"] = str(file_id)
            if path:
                ref["path"] = str(path)[:1024]
            if name:
                ref["name"] = str(name)[:512]
            size = item.get("size") or item.get("fs") or item.get("file_size")
            try:
                if size is not None:
                    ref["size"] = max(0, int(size))
            except (TypeError, ValueError):
                pass
            pickcode = item.get("pickcode") or item.get("pick_code") or item.get("pc")
            if pickcode:
                ref["pickcode"] = str(pickcode)[:128]
            refs.append(ref)
    return refs[:100]


def _provider_progress(nodes: Sequence[Dict[str, Any]]) -> Optional[float]:
    value = _provider_value(nodes, ("progress", "percent", "percentage", "completed_percent"))
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number > 100:
        return None
    return number


def _provider_message(nodes: Sequence[Dict[str, Any]]) -> Optional[str]:
    value = _provider_value(nodes, ("message", "msg", "error_msg", "status_text", "statusText", "error"))
    if value in (None, ""):
        return None
    text = re.sub(r"https?://\S+|(?:Cookie|cookie|token|Token|password|密码)[^\s，。；;]*", "[REDACTED]", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:240] or None


def _provider_next_check_at(nodes: Sequence[Dict[str, Any]]) -> Optional[str]:
    now = datetime.now(timezone.utc)
    deadlines: list[datetime] = []
    for name in ("next_check_at", "nextCheckAt", "retry_at", "retryAt", "retry_after", "retryAfter"):
        value = _provider_value(nodes, (name,))
        if value in (None, ""):
            continue
        delay = bounded_seconds(value)
        if delay is not None:
            if name in {"retry_after", "retryAfter"} or delay <= 1_000_000_000:
                when = not_before(now, delay)
            else:
                try:
                    when = datetime.fromtimestamp(delay, timezone.utc)
                except (OverflowError, OSError, ValueError):
                    when = datetime.max.replace(tzinfo=timezone.utc)
        else:
            parsed = _parse_provider_timestamp(value)
            if parsed is None:
                continue
            when = parsed
        deadlines.append(when)
    return max(deadlines).isoformat() if deadlines else None


def parse_share_receive_response(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize the safe, decision-relevant fields returned by 115.

    A successful HTTP response only acknowledges the request.  ``pending``
    means that 115 explicitly reported a live receive operation; ``duplicate``
    means 115 says the share was already received and must be reconciled with
    the target directory, never treated as a new successful transfer.
    """
    nodes = _provider_nodes(payload)
    code = safe_share_response_code(payload)
    if code is None:
        raw_code = _provider_value(nodes, ("error_code", "errcode", "errno", "code"))
        if raw_code not in (None, ""):
            code = str(raw_code)[:64]
    provider_id = _provider_value(nodes, ("receive_id", "receiveId", "record_id", "recordId", "task_id", "taskId", "rid", "id"))
    provider_id = str(provider_id)[:128] if provider_id not in (None, "") else None
    target_cid = _provider_value(nodes, ("target_cid", "targetCid", "cid", "parent_id", "parentId"))
    target_cid = str(target_cid)[:128] if target_cid not in (None, "") else None
    refs = _provider_file_refs(nodes)
    progress = _provider_progress(nodes)
    message = _provider_message(nodes)
    next_check_at = _provider_next_check_at(nodes)
    status_values: List[str] = []
    for node in nodes:
        for key in ("status", "state", "receive_state", "receiveState", "task_state", "taskState", "result"):
            value = node.get(key)
            if isinstance(value, bool):
                continue
            if value not in (None, ""):
                token = _provider_state_token(value)
                if token:
                    status_values.append(token)
    status_text = " ".join(status_values)
    explicit_failed = any(token in status_text for token in ("fail", "error", "reject", "cancel", "expire", "失败", "取消", "过期"))
    explicit_completed = any(token in status_values for token in ("success", "completed", "complete", "finished", "finish", "done", "成功", "已完成", "完成"))
    explicit_pending = any(token in status_text for token in ("pending", "process", "running", "queue", "wait", "等待", "进行"))
    # Do not infer duplication from generic provider messages such as
    # "already exists".  115 uses those messages for directory/file
    # conflicts too.  Only the documented business code or an explicit
    # duplicate status is strong enough to enter reconciliation.
    duplicate = code in DUPLICATE_SHARE_ERRNOS or any(
        token in status_text
        for token in ("duplicate", "already received", "已转存", "重复转存", "重复接收")
    )
    state = "failed" if explicit_failed else "duplicate" if duplicate else "pending" if explicit_pending else "completed" if explicit_completed else "unknown"
    if payload.get("state") is True and state == "unknown":
        state = "pending"
    return {
        "accepted": payload.get("state") in (True, 1),
        "duplicate": duplicate,
        "state": state,
        "providerCode": code,
        "providerReceiveId": provider_id,
        "providerProgress": progress,
        "providerTargetCid": target_cid,
        "providerFileRefs": refs,
        "providerMessage": message,
        "providerNextCheckAt": next_check_at,
        "terminal": state in {"completed", "failed"},
    }


def parse_offline_response(payload: Dict[str, Any], protocol: str, target_cid: str) -> Dict[str, Any]:
    """Normalize the 115 cloud-download submit response."""
    nodes = _provider_nodes(payload)
    code = safe_share_response_code(payload)
    raw_id = _provider_value(nodes, (
        "task_id", "taskId", "offline_id", "offlineId", "info_hash", "infoHash",
        "hash", "id",
    ))
    provider_id = str(raw_id)[:128] if raw_id not in (None, "") else None
    progress = _provider_progress(nodes)
    message = _provider_message(nodes)
    next_check_at = _provider_next_check_at(nodes)
    status_values: List[str] = []
    for node in nodes:
        for key in ("status", "state", "task_state", "taskState", "result"):
            value = node.get(key)
            if value in (None, "", True, False):
                continue
            if isinstance(value, (int, float)) or str(value).isdigit():
                status_values.append(_offline_output_status(value)[0])
            else:
                status_values.append(_provider_state_token(value))
    status_text = " ".join(item for item in status_values if item)
    failed = any(token in status_text for token in ("fail", "error", "reject", "cancel", "expire", "失败", "取消", "过期"))
    completed = any(token in status_values for token in ("success", "complete", "completed", "finished", "finish", "done", "成功", "完成"))
    pending = any(token in status_text for token in ("pending", "process", "running", "queue", "wait", "等待", "进行"))
    # Different 115 clients expose acceptance as a boolean ``state``, a
    # textual SUCCESS/processing state, or a zero business error code with a
    # task/hash identifier.  Treat only those explicit success signals as
    # accepted; an arbitrary response object must remain unconfirmed.
    explicit_success_code = str(code or "").lower() in {"0", "ok", "success", "200"}
    state = "failed" if failed else "completed" if completed else "pending" if pending else "unknown"
    accepted = (
        payload.get("state") in (True, 1)
        or any(node.get("state") in (True, 1) for node in nodes)
        or state in {"pending", "completed"}
        or (explicit_success_code and provider_id is not None)
    )
    if state == "unknown" and accepted:
        state = "pending"
    return {
        "type": "offline",
        "protocol": protocol,
        "accepted": bool(accepted),
        "state": state,
        "providerCode": code,
        "providerReceiveId": provider_id,
        "providerProgress": progress,
        "providerTargetCid": str(target_cid or "") or None,
        "providerFileRefs": [],
        "providerMessage": message,
        "providerNextCheckAt": next_check_at,
        "terminal": state in {"completed", "failed"},
    }


def get_httpx_client(proxy: Optional[str] = None, *, direct: bool = False) -> httpx.AsyncClient:
    """Helper to create an async client with optional HTTP proxy."""
    # httpx automatically respects http_proxy/https_proxy env variables if proxy is not explicitly passed.
    # But if proxy is passed from AppConfig, we will use it explicitly.
    limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
    if proxy and proxy.strip():
        return httpx.AsyncClient(proxy=proxy.strip(), limits=limits, timeout=30.0)
    return httpx.AsyncClient(limits=limits, timeout=30.0, trust_env=not direct)

class CloudFile:
    def __init__(self, id: str, name: str, path: str, size: int, is_directory: bool, modified_at: Optional[str] = None, pickcode: Optional[str] = None, parent_id: Optional[str] = None):
        self.id = id
        self.name = name
        self.path = path
        self.size = size
        self.is_directory = is_directory
        self.modified_at = modified_at
        self.pickcode = pickcode
        # 115 deletes and moves by id and want the parent's id alongside; the
        # listing that produced this row already knows it, so carry it rather
        # than making every caller resolve the path back into an id.
        self.parent_id = parent_id

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "isDirectory": self.is_directory,
            "modifiedAt": self.modified_at,
            "pickcode": self.pickcode
        }

@dataclass(frozen=True)
class OfflineTaskOutput:
    file_id: str
    size: int


class Pan115Client:
    # 115 caps a directory listing at 1000 rows per page.
    LIST_PAGE_SIZE = 1000

    def __init__(self, instance_id: str, name: str, config: Dict[str, Any], proxy: Optional[str] = None,
                 conn: Optional[sqlite3.Connection] = None, *, direct: bool = False):
        self.instance_id = instance_id
        self.name = name
        self.app_id = config.get("appId", "")
        self.app_name = config.get("appName", "automedia")
        self.cookie = config.get("cookie", "")
        self.login_app = str(config.get("loginApp") or "web").strip().lower() or "web"
        self.credential_source = str(config.get("credentialSource") or "").strip() or None
        self.user_agent = str(config.get("userAgent") or "Mozilla/5.0").strip() or "Mozilla/5.0"
        self.proxy = proxy
        self.direct = direct
        self._directory_conn = conn
        self.guard = Pan115GuardRegistry.get(instance_id, conn=conn)
        self._recycled: Dict[str, float] = {}

    # 115 recycles asynchronously: for a short while after `rb/delete` comes
    # back, the directory listing still carries the row.  A caller that deletes
    # a file and immediately reads the directory back would be told the file is
    # still there -- which, when it is checking who owns a name, reads as "some
    # other file holds this name" and aborts work that in fact succeeded.
    RECYCLED_MEMORY_SECONDS = 180

    def _forget_stale_recycled(self) -> None:
        now = time.monotonic()
        for fid, at in list(self._recycled.items()):
            if now - at > self.RECYCLED_MEMORY_SECONDS:
                self._recycled.pop(fid, None)

    def _drop_recycled(self, files: List[CloudFile]) -> List[CloudFile]:
        self._forget_stale_recycled()
        if not self._recycled:
            return files
        return [item for item in files if item.id not in self._recycled]

    def _apply_cookie(self, headers: Dict[str, str]) -> Dict[str, str]:
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _browser_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"User-Agent": self.user_agent}
        if extra:
            headers.update(extra)
        return self._apply_cookie(headers)

    @staticmethod
    def _json_object(response: httpx.Response, error: RuntimeError) -> Dict[str, Any]:
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            raise error from exc
        if not isinstance(payload, dict):
            raise error
        return payload

    @staticmethod
    def _safe_json(response: httpx.Response, operation: str) -> Dict[str, Any]:
        return Pan115Client._json_object(response, Pan115ShareUncertainError(f"115 {operation}返回格式异常"))

    async def _request(
        self,
        method: str,
        url: str,
        *,
        kind: str = "read",
        priority: int = 20,
        cache_key: Optional[str] = None,
        cache_ttl: float = 0,
        cache_predicate: Optional[Callable[[httpx.Response], bool]] = None,
        bypass_cache: bool = False,
        authorize_send: Optional[Callable[[],None]] = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """The only network entry point for authenticated 115 requests."""
        # Capture from the caller *before* the account coordinator queues
        # the operation on its independent, persistent worker. A worker's
        # inherited ContextVar state is neither this request's authority nor
        # permission to apply that context to ordinary requests.
        from app.services.wash_request_fence import capture_wash_request, capture_read_budget
        check_wash=capture_wash_request(self.instance_id,method,url,kwargs)
        check_reads=capture_read_budget(method)
        async def operation() -> httpx.Response:
            proxy = (self.proxy or "").strip() or None
            async with self.guard.http.borrow(
                (proxy, self.direct), lambda: get_httpx_client(proxy, direct=self.direct),
            ) as client:
                if check_wash is not None:
                    check_wash()
                if check_reads is not None:
                    check_reads()
                if authorize_send is not None:
                    authorize_send()
                if kind == "observation":
                    # Bound the body even when the provider ignores page_size.
                    # Preserve HTTP risk/credential headers even on an oversized body.
                    async with asyncio.timeout(15), client.stream(method,url,**kwargs) as remote:
                        headers={k:v for k,v in remote.headers.items() if k.lower() in ("content-type","retry-after")}
                        if remote.status_code in (401,403,405,429):
                            # Signal the account coordinator immediately: never drain a risk response.
                            return httpx.Response(remote.status_code,headers=headers,request=remote.request)
                        chunks=bytearray()
                        async for chunk in remote.aiter_bytes(chunk_size=16384):
                            if len(chunks)+len(chunk)>262144:
                                chunks.clear()
                                break
                            chunks.extend(chunk)
                        return httpx.Response(remote.status_code,
                            headers=headers,
                            content=bytes(chunks),request=remote.request)
                return await client.request(method, url, **kwargs)

        return await self.guard.execute(
            operation,
            kind=kind,
            authenticated=True,
            priority=priority,
            cache_key=cache_key,
            cache_ttl=cache_ttl,
            cache_predicate=cache_predicate,
            bypass_cache=bypass_cache,
        )

    async def directory_sample(self, path: str) -> dict:
        """Count one directory page only; never enumerate names or subsequent pages."""
        cid = await self._get_dir_id(path, fresh=True)
        response = await self._request(
            "GET", "https://webapi.115.com/files",
            params={"aid": "1", "cid": cid, "show_dir": "1",
                    "limit": str(self.LIST_PAGE_SIZE), "offset": "0"},
            headers=self._browser_headers(), bypass_cache=True,
        )
        result = self._json_object(response, Pan115DirectoryResponseError())
        rows = result.get("data")
        total = _nonnegative_provider_int(result.get("count"))
        if (result.get("state") not in (True, 1) or not isinstance(rows, list)
                or len(rows) > self.LIST_PAGE_SIZE
                or (result.get("cid") not in (None, "") and str(result["cid"]) != cid)
                or (result.get("offset") is not None and _nonnegative_provider_int(result["offset"]) != 0)
                or (total is not None and (total < len(rows) or total > 0 and not rows))):
            raise Pan115DirectoryResponseError()
        folders = 0
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise Pan115DirectoryResponseError()
            file_id = row.get("fid") or row.get("file_id")
            directory = row.get("file_type") in (0, "0") or (
                row.get("file_type") not in (1, "1") and not file_id)
            identifier = row.get("cid") if directory else file_id
            parent = row.get("pid") if directory else row.get("cid")
            if (not isinstance(identifier, (str, int)) or isinstance(identifier, bool)
                    or not str(identifier) or str(identifier) in seen
                    or (parent not in (None, "") and str(parent) != cid)):
                raise Pan115DirectoryResponseError()
            seen.add(str(identifier))
            folders += int(directory)
        return {"sampleFolders": folders, "sampleFiles": len(rows) - folders,
                "total": total, "partial": total is None or total != len(rows)}

    async def list(
        self, path: str, *, strict: bool = False, fresh: bool = False,
        max_items: int | None = None,
    ) -> List[CloudFile]:
        """List one directory, following 115's pagination to the last page.

        `strict` turns a provider-side failure into an exception instead of an
        empty list: callers that decide what to delete must be able to tell
        "this directory is empty" apart from "this listing did not come back".
        `fresh` still uses the account coordinator, but neither the path lookup
        nor any listing page may reuse a cached or older in-flight response.
        `max_items` stops row enumeration and pagination at the requested bound;
        callers needing completeness request one extra row to detect truncation.
        """
        return await self._list_directory(path, strict=strict, fresh=fresh, max_items=max_items)

    async def list_bound_directory(self, path: str, directory_id: str, *, max_items: int) -> List[CloudFile]:
        """Read fresh pages and verify the directory ID and complete page counts."""
        from app.services.wash_request_fence import bound_directory

        with bound_directory(path, directory_id):
            return await self._list_directory(
                path, strict=True, fresh=True, max_items=max_items, expected_directory_id=directory_id,
            )

    async def _list_directory(
        self, path: str, *, strict: bool, fresh: bool, max_items: int | None,
        expected_directory_id: str | None = None,
    ) -> List[CloudFile]:
        if max_items is not None and (type(max_items) is not int or max_items < 1):
            raise ValueError("目录读取上限须为正整数")
        headers = self._browser_headers()
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p.startswith("/") and clean_p != "":
            clean_p = "/" + clean_p
        cid = (
            await self._get_dir_id(clean_p, fresh=True)
            if fresh
            else await self.get_dir_id(clean_p)
        )
        if expected_directory_id is not None and cid != expected_directory_id:
            raise Pan115DirectoryError("原转存目录身份已变化")

        from app.services.wash_request_fence import strict_selection

        wash_read = strict_selection()
        page_limit = min(50, max_items or 50) if wash_read else min(self.LIST_PAGE_SIZE, max_items or self.LIST_PAGE_SIZE)
        files: List[CloudFile] = []
        offset = 0
        expected_total = None
        seen: set[str] = set()
        pages = 0
        while True:
            pages += 1
            if strict and pages > 32:
                raise Pan115DirectoryError("原转存目录超过分页核对范围")
            resp = await self._request(
                "GET",
                "https://webapi.115.com/files",
                params={
                    "aid": "1",
                    "cid": cid,
                    "show_dir": "1",
                    "limit": str(page_limit),
                    "offset": str(offset),
                },
                headers=headers,
                # The offset belongs in the key: without it page 2 would be
                # served page 1 out of the cache and the walk would never end.
                cache_key=f"list:{cid}:{offset}",
                cache_ttl=110,
                cache_predicate=self._cacheable_business_response,
                bypass_cache=fresh,
            )
            r = self._json_object(resp, Pan115DirectoryResponseError())
            if r.get("state") not in (True, 1):
                logger.error(f"115 list error for {path}: {r.get('error') or r.get('message')}")
                # A page that fails halfway would otherwise look like a shorter
                # directory, which is exactly the lie a caller must not be told.
                if strict or offset:
                    raise Pan115DirectoryResponseError()
                return []

            rows = r.get("data") if strict else r.get("data") or []
            if not isinstance(rows, list):
                raise Pan115DirectoryResponseError()
            if strict:
                count = _nonnegative_provider_int(r.get("count"))
                response_offset = r.get("offset")
                response_cid = r.get("cid")
                if count is None:
                    raise Pan115DirectoryError("原转存目录分页结果不完整或已变化")
                if wash_read and (len(rows) > page_limit or count > page_limit):
                    raise Pan115WashParentOverflowError()
                if (expected_total not in (None, count)
                        or (response_offset is not None and _nonnegative_provider_int(response_offset) != offset)
                        or (response_cid not in (None, "") and str(response_cid) != cid)
                        or offset + len(rows) > count
                        or (not rows and offset < count)):
                    raise Pan115DirectoryError("原转存目录分页结果不完整或已变化")
                expected_total = count
            for row in rows:
                if not isinstance(row, dict):
                    raise Pan115DirectoryResponseError()
                file_id = row.get("fid") or row.get("file_id")
                directory_id = row.get("cid")
                file_type = row.get("file_type")
                if file_type in (0, "0"):
                    is_dir = True
                elif file_type in (1, "1"):
                    is_dir = False
                else:
                    is_dir = not bool(file_id)
                fid_value = directory_id if is_dir else file_id
                name_value = row.get("n") or row.get("name")
                size_value = row.get("s")
                if size_value in (None, ""):
                    size_value = row.get("size")
                pickcode = row.get("pc") or row.get("pick_code") or row.get("pickcode")
                alias_groups = (
                    ("fid", "file_id"),
                    ("n", "name"),
                    ("s", "size"),
                    ("pc", "pick_code", "pickcode"),
                )
                aliases_conflict = any(
                    len({
                        str(row[key])
                        for key in keys
                        if row.get(key) not in (None, "")
                    }) > 1
                    for keys in alias_groups
                )
                size_type_invalid = (
                    isinstance(size_value, bool)
                    or not isinstance(size_value, (str, int, type(None)))
                )
                try:
                    fsize = int(size_value or 0)
                except (TypeError, ValueError):
                    raise Pan115DirectoryResponseError() from None
                if strict and (
                    aliases_conflict
                    or isinstance(fid_value, bool)
                    or not isinstance(fid_value, (str, int))
                    or not str(fid_value)
                    or not isinstance(name_value, str)
                    or not name_value
                    or "/" in name_value
                    or "\x00" in name_value
                    or type(is_dir) is not bool
                    or size_type_invalid
                    or fsize < 0
                    or (
                        not is_dir
                        and (
                            size_value in (None, "")
                            or not isinstance(pickcode, str)
                            or not pickcode.strip()
                        )
                    )
                ):
                    raise Pan115DirectoryResponseError()
                fid = str(fid_value)
                fname = str(name_value or "")
                fpath = clean_p.rstrip("/") + "/" + fname
                if strict:
                    parent = row.get("pid") if is_dir else row.get("cid")
                    if fid in seen or (parent not in (None, "") and str(parent) != cid):
                        raise Pan115DirectoryError("原转存目录条目重复或归属已变化")
                    seen.add(fid)
                files.append(CloudFile(
                    id=fid,
                    name=fname,
                    path=fpath,
                    size=fsize,
                    is_directory=is_dir,
                    pickcode=pickcode or "",
                    parent_id=cid,
                ))
                if max_items is not None and len(files) >= max_items:
                    return files

            offset += len(rows)
            if expected_total is not None:
                if offset == expected_total:
                    break
                continue
            total = int(r.get("count") or 0)
            if len(rows) < self.LIST_PAGE_SIZE or offset >= total:
                break
        current = self._drop_recycled(files)
        if expected_directory_id is not None and len(current) != len(files):
            raise Pan115DirectoryError("原转存目录在核对期间发生变化")
        return current

    async def folders(self, cid: str = "0") -> Dict[str, Any]:
        headers = self._browser_headers()
        resp = await self._request(
            "GET",
            "https://webapi.115.com/files",
            params={"cid": cid, "show_dir": "1", "limit": "1000"},
            headers=headers,
            cache_key=f"folders:{cid}",
            cache_ttl=120,
            cache_predicate=self._cacheable_business_response,
        )
        payload = self._json_object(resp, Pan115DirectoryResponseError())
        if not payload.get("state"):
            raise RuntimeError("115 获取文件夹失败")
        folders = []
        for row in payload.get("data", []):
            # A file row carries `cid` too — the id of the folder it sits in —
            # so presence of `cid` says nothing.  `fid` is what separates the
            # two, exactly as in `list`: with it the row is a file, and reading
            # its `cid` as a folder id walks the picker back to the parent.
            is_dir = "fid" not in row or str(row.get("file_type", "")) == "0"
            if is_dir and row.get("n"):
                folders.append({
                    "cid": str(row.get("cid") or ""),
                    "name": str(row.get("n") or row.get("fn")),
                    "pid": str(row.get("pid") or cid),
                })
        crumbs = [
            {"cid": str(item.get("cid") or "0"), "name": str(item.get("name"))}
            for item in payload.get("path", [])
            if isinstance(item, dict) and item.get("name")
        ]
        # Build the path here rather than in the browser.  The root is
        # identified by its cid, so a directory that happens to be named
        # "根目录" or "/" keeps its segment instead of being filtered out by a
        # name comparison.
        segments = [
            item["name"].strip()
            for item in crumbs if item["cid"] != "0" and item["name"].strip()
        ]
        return {
            "currentCid": cid,
            "folders": folders,
            "crumbs": crumbs,
            "currentPath": f"/{'/'.join(segments)}" if segments else "",
        }

    async def search(self, query: str, path: Optional[str] = None) -> List[CloudFile]:
        headers = self._apply_cookie({})
        cid = await self.get_dir_id(path) if path else "0"
        resp = await self._request(
            "GET",
            # The pro API requires an application prefix.  The unscoped
            # endpoint may return an HTTP error even with a valid cookie,
            # which used to make duplicate receive reconciliation look like
            # an empty temporary directory.
            "https://proapi.115.com/android/files/search",
            params={
                "aid": "1",
                "cid": cid,
                "offset": "0",
                "limit": "100",
                "show_dir": "1",
                "type": "99",
                "search_value": query,
            },
            headers=headers,
            cache_key=f"search:{cid}:{query}",
            cache_ttl=60,
            cache_predicate=self._cacheable_business_response,
        )
        payload = self._json_object(resp, Pan115DirectoryResponseError())
        if not payload.get("state"):
            logger.error("115 search returned an unsuccessful state")
            return []
        rows: Any = payload.get("data")
        if isinstance(rows, dict):
            rows = rows.get("list") or rows.get("data") or rows.get("items")
        if not isinstance(rows, list):
            rows = payload.get("list") or payload.get("items") or []
        if not isinstance(rows, list):
            rows = []

        files = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            file_id = row.get("fid") or row.get("file_id") or row.get("id") or row.get("cid")
            file_name = row.get("fn") or row.get("n") or row.get("name") or row.get("file_name")
            if not file_id or not file_name:
                continue
            result_path = row.get("path")
            if not result_path:
                parent_cid = row.get("pid") or (row.get("cid") if row.get("fid") else None)
                if path and str(parent_cid) != cid:
                    continue
                result_path = (path or "").rstrip("/") + "/" + str(file_name)
            files.append(CloudFile(
                id=str(file_id),
                name=str(file_name),
                path=result_path,
                size=int(row.get("fs") or row.get("s") or row.get("size") or 0),
                is_directory=(
                    row.get("fc") == "0"
                    or str(row.get("file_type") or "") == "0"
                    or bool(row.get("is_dir"))
                ),
                modified_at=row.get("upldr") or row.get("mtime") or row.get("updated_at"),
                pickcode=row.get("pc") or row.get("pick_code") or row.get("pickcode"),
            ))
        return files

    async def direct_link(
        self, pickcode: str, path: str, user_agent: Optional[str] = None
    ) -> str:
        """Resolve a playable URL for ``pickcode``.

        115 issues the URL against the User-Agent that asked for it and answers
        403 to any other one, so the player's own User-Agent has to be the one
        on this request.  The request body and the response are both wrapped in
        the provider's own encoding (see :mod:`app.services.pan115_cipher`);
        plain parameters are rejected with 参数错误.
        """
        agent = (user_agent or "").strip() or self.user_agent
        cached = _cached_direct_link(self.instance_id, pickcode, agent)
        if cached:
            return cached
        key = pan115_cipher.generate_key()
        body = json.dumps({"pickcode": pickcode}, separators=(",", ":")).encode()
        resp = await self._request(
            "POST",
            "https://proapi.115.com/app/chrome/downurl",
            params={"t": int(time.time())},
            data={"data": pan115_cipher.encode(body, key)},
            headers=self._browser_headers({"User-Agent": agent}),
            priority=0,
        )
        r = self._json_object(resp, Pan115DirectLinkError("115 直链响应格式异常"))
        if not r.get("state") or not isinstance(r.get("data"), str):
            message = str(r.get("error") or r.get("msg") or "").strip()
            if _file_is_gone(message):
                raise Pan115FileGoneError()
            # 没有文案时 errno 就是仅有的线索，留着它——它不是敏感信息，
            # 而排查一条取不到的直链，靠的就是这个数字。
            detail = message or (
                f"错误码 {r['errno']}" if str(r.get("errno") or "").strip() else ""
            )
            raise Pan115DirectLinkError(
                "115 没有返回可用的直链" + (f"：{detail}" if detail else "")
            )
        try:
            payload = json.loads(pan115_cipher.decode(r["data"], key))
        except (ValueError, TypeError) as exc:
            raise Pan115DirectLinkError("115 返回的直链无法解密") from exc
        # The response is keyed by file id and holds exactly the one file asked for.
        entry = next(iter(payload.values()), None) if isinstance(payload, dict) else None
        location = entry.get("url") if isinstance(entry, dict) else None
        url = location.get("url") if isinstance(location, dict) else None
        if not isinstance(url, str) or not url:
            raise Pan115DirectLinkError("115 的响应里没有直链地址")
        _store_direct_link(self.instance_id, pickcode, agent, url)
        return url

    @staticmethod
    def _directory_id(payload: Dict[str, Any]) -> Optional[str]:
        """Read every documented directory-ID shape without accepting empty values."""
        sources = [payload]
        if isinstance(payload.get("data"), dict):
            sources.append(payload["data"])
        for source in sources:
            for field in ("id", "cid", "file_id"):
                value = source.get(field)
                if isinstance(value, bool) or value is None:
                    continue
                if isinstance(value, (str, int)):
                    directory_id = str(value).strip()
                    if directory_id and directory_id.lower() not in {"none", "null", "undefined"}:
                        return directory_id
        return None

    @staticmethod
    def _cacheable_business_response(response: httpx.Response) -> bool:
        """只把 115 确认办成了的响应留在缓存里。

        HTTP 200 不等于这次操作成功：115 惯用 200 + ``state: false`` 报业务
        失败。把那种响应缓存下来，接下来一整个 TTL 内的每一次重试都不会真的
        发请求，直接拿到同一份失败——用户在界面上连点几次「重试」，看到的是
        一模一样的错误，因为根本没有重试发生。
        """
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return False
        if not isinstance(payload, dict):
            return False
        state = payload.get("state")
        # 少数端点（离线任务列表）成功时压根不带 state。没有这个字段就没有
        # 「失败」的证据，按可缓存处理，行为和改动之前一致。
        return True if state is None else state in (True, 1, "true", "1")

    @classmethod
    def _cacheable_directory_response(cls, response: httpx.Response) -> bool:
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return False
        if not isinstance(payload, dict) or payload.get("state") not in (True, 1):
            return False
        # id 0 is how 115 says the directory is missing; caching that for ten
        # minutes would hide a folder created in the meantime.
        directory_id = cls._directory_id(payload)
        return bool(directory_id) and directory_id != "0"

    @staticmethod
    def _directory_not_found(payload: Dict[str, Any]) -> bool:
        message = str(payload.get("error") or payload.get("message") or "").lower()
        return any(token in message for token in ("不存在", "not exist", "not found"))

    @staticmethod
    def _directory_already_exists(payload: Dict[str, Any]) -> bool:
        message = str(payload.get("error") or payload.get("message") or "").lower()
        return any(token in message for token in ("已存在", "already exists", "already exist"))

    async def get_dir_id(self, path: str) -> str:
        return await self._get_dir_id(path, fresh=False)

    async def _get_dir_id(self, path: str, *, fresh: bool) -> str:
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p or clean_p == "/":
            return "0"
        if not clean_p.startswith("/"):
            clean_p = "/" + clean_p

        headers = self._apply_cookie({})
        resp = await self._request(
            "GET",
            "https://webapi.115.com/files/getid",
            params={"path": clean_p},
            headers=headers,
            priority=15,
            cache_key=f"dir-id:{clean_p}",
            cache_ttl=600,
            cache_predicate=self._cacheable_directory_response,
            bypass_cache=fresh,
        )
        r = self._json_object(resp, Pan115DirectoryResponseError())
        if r.get("state") in (True, 1):
            directory_id = self._directory_id(r)
            # A missing directory comes back as state true, an empty error and
            # a literal id of 0.  Zero is the root, and the root is already
            # handled above, so no non-empty path can legitimately resolve to
            # it -- reading it as "found" makes ensure_dir_id skip creating the
            # folder and move_file_id drop the file straight into the root.
            if directory_id == "0":
                raise FileNotFoundError(clean_p)
            if directory_id:
                return directory_id
            raise Pan115DirectoryResponseError()
        if self._directory_not_found(r):
            raise FileNotFoundError(clean_p)
        raise Pan115DirectoryError("115 未明确确认目录状态")

    async def mkdir(self, pid: str, cname: str) -> str:
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {"pid": pid, "cname": cname}
        resp = await self._request(
            "POST", "https://webapi.115.com/files/add", data=data, headers=headers,
            kind="write", priority=30,
        )
        r = self._json_object(resp, Pan115DirectoryResponseError())
        if r.get("state"):
            directory_id = self._directory_id(r)
            if not directory_id:
                if self._directory_already_exists(r):
                    raise Pan115DirectoryAlreadyExistsError()
                raise Pan115DirectoryResponseError()
            self.invalidate_directory_cache(pid)
            self.invalidate_directory_cache(directory_id)
            return directory_id
        if self._directory_already_exists(r):
            raise Pan115DirectoryAlreadyExistsError()
        raise Pan115DirectoryError("115 未明确确认目录创建状态")

    async def ensure_dir_id(self, path: str, *, before_create: Callable[[], None] = lambda: None) -> str:
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p or clean_p == "/":
            return "0"
        if not clean_p.startswith("/"):
            clean_p = "/" + clean_p

        conn = getattr(self, "_directory_conn", None)
        if conn is not None and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_directory_intent'"
        ).fetchone():
            from app.application.cloud_directory import ensure_bound_directory

            raw = (path or "").strip()
            canonical = raw.removeprefix("/根目录") if raw.startswith("/根目录/") else raw
            canonical = canonical if canonical.startswith("/") else "/" + canonical
            if canonical != clean_p:
                raise Pan115DirectoryError("目录路径包含不明确的根目录别名")
            return await ensure_bound_directory(conn, self, self.instance_id, canonical, before_create)

        try:
            return await self.get_dir_id(clean_p)
        except FileNotFoundError:
            parts = [p for p in clean_p.split("/") if p]
            current_id = "0"
            curr_path = ""
            for part in parts:
                curr_path += "/" + part
                try:
                    current_id = await self.get_dir_id(curr_path)
                except FileNotFoundError:
                    try:
                        before_create()
                        current_id = await self.mkdir(current_id, part)
                    except Pan115DirectoryAlreadyExistsError:
                        self.invalidate_directory_path_cache(curr_path)
                        current_id = await self.get_dir_id(curr_path)
                    self.invalidate_directory_path_cache(curr_path)
            return current_id

    @staticmethod
    def _confirm_file_write(response: httpx.Response) -> None:
        payload = Pan115Client._json_object(response, Pan115DirectoryResponseError())
        if payload.get("state") not in (True, 1):
            raise RuntimeError("115 未确认文件操作成功")

    wash_fence_supported = True

    async def rename_file(self, fid: str, new_name: str, *, authorize_send: Optional[Callable[[],None]] = None):
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {"fid": fid, "file_name": new_name}
        response = await self._request(
            "POST", "https://webapi.115.com/files/edit", data=data, headers=headers,
            kind="write", priority=30,authorize_send=authorize_send,
        )
        self._confirm_file_write(response)
        self.guard.invalidate_cache_prefix("list:")

    def invalidate_directory_cache(self, cid: str) -> None:
        # 目录列表是一页一个 key（``list:{cid}:{offset}``），所以要连着页码一起
        # 丢；末尾这个冒号不能省，不然 ``list:12`` 会把 ``list:123`` 也带走。
        self.guard.invalidate_cache_prefix(f"list:{cid}:")
        self.guard.invalidate_cache(f"folders:{cid}")

    def invalidate_directory_path_cache(self, *paths: str) -> None:
        for path in paths:
            clean_p = (path or "").replace("/根目录", "").strip()
            if clean_p and not clean_p.startswith("/"):
                clean_p = "/" + clean_p
            if clean_p:
                self.guard.invalidate_cache(f"dir-id:{clean_p}")

    async def move_file_id(self, fid: str, to_cid: str, *, authorize_send: Optional[Callable[[],None]] = None):
        if authorize_send is None:
            await self.move_file_ids([fid], to_cid)
        else:
            await self.move_file_ids([fid], to_cid, authorize_send=authorize_send)

    async def move_file_ids(self, fids: Sequence[str], to_cid: str, *, authorize_send: Optional[Callable[[],None]] = None):
        """把若干个文件搬进同一个目录，一次请求。

        写请求之间要隔 3 秒（``Pan115RequestCoordinator.WRITE_INTERVAL``），
        所以一个 157 集的整季包逐个搬就是 8 分钟纯等待。``files/move`` 收的是
        ``fid[0]``、``fid[1]``…… 的下标形式——单文件时本来就是这么发的，
        ``rb/delete`` 也是同一套约定。

        调用方**必须**自己核对文件到没到位：批量语义没法在不发写请求的前提下
        证实，所以这里只负责发一次，谁没搬过去由调用方逐个补。
        """
        ids = [str(fid) for fid in fids if str(fid)]
        if not ids:
            return
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data: Dict[str, Any] = {"pid": to_cid, "files_id": ",".join(ids)}
        for index, fid in enumerate(ids):
            data[f"fid[{index}]"] = fid
        response = await self._request(
            "POST", "https://webapi.115.com/files/move", data=data, headers=headers,
            kind="write", priority=30,authorize_send=authorize_send,
        )
        self._confirm_file_write(response)
        self.guard.invalidate_cache_prefix("list:")
        self.invalidate_directory_cache(to_cid)

    @staticmethod
    def _share_api_base(url: str = "") -> str:
        """Use the same API host as a CDN share page when possible."""
        host = safe_urlsplit(url or "").netloc.lower()
        if host == "115cdn.com" or host.endswith(".115cdn.com"):
            return "https://115cdn.com/webapi"
        return "https://webapi.115.com"

    async def _share_snap_page(
        self,
        endpoint: str,
        share_code: str,
        receive_code: str,
        cid: str,
        offset: int,
        limit: int = 100,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Read one page of a share listing, or say why it cannot be read.

        Both the whole-share receive and the selective walk ask 115 the same
        question and have to read the same refusals out of the answer; keeping
        one reader means a new failure code is understood by both.
        """

        from app.services.wash_request_fence import strict_selection
        strict = strict_selection()
        cache_key = "share-snap:" + hashlib.sha256(
            f"{share_code}\0{receive_code}\0{cid}\0{offset}\0{limit}".encode("utf-8")
        ).hexdigest()
        response = await self._request(
            "GET",
            f"{endpoint}/share/snap",
            params={
                "share_code": share_code,
                "receive_code": receive_code,
                "cid": str(cid),
                "offset": str(offset),
                "limit": str(limit),
            },
            headers=self._browser_headers(),
            kind="read",
            priority=12,
            cache_key=f"{endpoint}:{cache_key}",
            cache_ttl=60, bypass_cache=strict,
            cache_predicate=self._cacheable_business_response,
        )
        payload = self._safe_json(response, "分享内容")
        if not isinstance(payload, dict) or not payload.get("state"):
            failure = classify_share_failure(payload if isinstance(payload, dict) else {})
            if failure == "access_code_invalid":
                raise Pan115AccessCodeError("115 分享访问码无效")
            if failure in {"share_expired", "share_cancelled"}:
                raise Pan115ShareInvalidError("115 分享链接已明确失效或取消", failure)
            raise Pan115ShareUncertainError(
                "115 未明确确认分享内容"
                + share_failure_suffix(payload if isinstance(payload, dict) else {})
            )

        total: Optional[int] = None
        for key in ("count", "total", "total_count", "totalCount"):
            raw_total = payload.get(key)
            if raw_total in (None, "") and isinstance(payload.get("data"), dict):
                raw_total = payload["data"].get(key)
            try:
                if raw_total not in (None, ""):
                    total = max(0, int(raw_total))
                    break
            except (TypeError, ValueError):
                continue

        if strict:
            data = payload.get("data")
            strict_rows = data if isinstance(data,list) else next(
                (d[k] for d in (data,payload) if isinstance(d,dict)
                 for k in ("list","items","data") if isinstance(d.get(k),list)),None)
            if (payload.get("state") not in (True,1) or total is None or not isinstance(strict_rows,list)
                or len(strict_rows)>limit or any(not isinstance(r,dict) for r in strict_rows)
                or any((("offset" in d and _nonnegative_provider_int(d["offset"])!=offset)
                        or any(k in d and (_nonnegative_provider_int(d[k])!=total or total is None)
                               for k in ("count","total","total_count","totalCount")))
                       for d in (data,payload) if isinstance(d,dict))):
                raise Pan115ShareUncertainError("单来源清单格式或页数不明确")
            return strict_rows,total
        rows: Any = payload.get("data")
        if isinstance(rows, dict):
            rows = rows.get("list") or rows.get("data") or rows.get("items")
        if not isinstance(rows, list):
            rows = payload.get("list") or payload.get("items") or []
        if not isinstance(rows, list):
            rows = []
        return [row for row in rows if isinstance(row, dict)], total

    async def _share_file_ids(
        self,
        share_code: str,
        receive_code: str,
        *,
        api_base: Optional[str] = None,
    ) -> List[str]:
        """Read the share snapshot and return IDs required by receive.

        The 115 receive endpoint accepts the target directory and the source
        file IDs.  Sending only ``share_code``/``receive_code`` can return an
        apparently accepted response without creating a usable receive task,
        which was the root of the previous "转存成功但目录为空" reports.
        """
        endpoint = (api_base or "https://webapi.115.com").rstrip("/")
        file_ids: List[str] = []
        seen: set[str] = set()
        offset = 0
        total: Optional[int] = None
        # A season pack may be larger than the default 100-row page.  Keep
        # this bounded (and serial) while still including every root item
        # that 115 says is part of the share.
        while offset < 1000 and (total is None or offset == 0 or len(file_ids) < min(total, 1000)):
            rows, page_total = await self._share_snap_page(
                endpoint, share_code, receive_code, "0", offset,
            )
            if page_total is not None:
                total = page_total
            for row in rows:
                file_id = _share_row_id(row)
                if file_id and file_id not in seen:
                    seen.add(file_id)
                    file_ids.append(file_id)
            if len(rows) < 100 or not rows:
                break
            offset += 100
        if not file_ids:
            raise Pan115ShareUncertainError("115 分享未返回可转存文件")
        return file_ids[:1000]

    # A 连载合集 can hold hundreds of shows.  Reading it is bounded on three
    # axes at once, because any one of them alone still allows a walk that
    # never ends: how many folders are opened, how long it may take, and how
    # many files are brought back.  Hitting any bound stops the walk and is
    # reported as such -- a partial listing that claims to be complete is the
    # one outcome worth avoiding.
    SHARE_WALK_MAX_DIRECTORIES = 200
    SHARE_WALK_MAX_SECONDS = 300
    SHARE_WALK_MAX_FILES = 5000
    # Depth at which an unmatched folder stops being worth opening.  A pack is
    # usually 分区/剧名/文件 or 剧名/文件, so the first two levels are read
    # regardless; below that, only a folder on a path that already names the
    # wanted work is opened.
    SHARE_WALK_FREE_DEPTH = 2
    # Even a path that names the work stops somewhere.  Four levels covers
    # 分区/剧名/季/文件 with room to spare; deeper than that a pack is nesting
    # extras, and every level costs a rate-limited request.
    SHARE_WALK_MAX_DEPTH = 4

    async def walk_share(
        self,
        url: str,
        *,
        names_work: Optional[Callable[[str], bool]] = None,
        max_directories: Optional[int] = None,
        max_seconds: Optional[float] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        """List the files inside a share, folders included.

        ``_share_file_ids`` reads only the share root because that is all a
        whole-share receive needs.  Choosing single episodes out of a pack
        needs the names and sizes further down, which is a different and much
        more expensive question -- every folder costs a request, and the
        client keeps a one-second floor between reads.

        ``names_work`` decides whether a folder name names the work being
        looked for; it prunes the walk, it does not decide what is kept.  The
        caller matches the files it gets back.
        """

        share_code, receive_code = self._share_credentials(url)
        if not share_code:
            raise Pan115ShareUncertainError("无法识别 115 分享码")
        if not receive_code and "#" in url:
            fragment = url.split("#")[-1]
            receive_code = fragment.split("=")[-1] if "=" in fragment else fragment
        endpoint = self._share_api_base(url)
        directory_budget = int(max_directories or self.SHARE_WALK_MAX_DIRECTORIES)
        deadline = time.monotonic() + float(max_seconds or self.SHARE_WALK_MAX_SECONDS)

        files: List[Dict[str, Any]] = []
        visited = 0
        truncated: Optional[str] = None
        # (cid, path names, whether the path already names the work, depth)
        stack: List[Tuple[str, Tuple[str, ...], bool, int]] = [("0", (), False, 0)]
        seen_cids: set[str] = {"0"}

        from app.services.wash_request_fence import strict_selection
        strict=strict_selection()
        seen_ids=set()
        pages = 0
        while stack:
            if visited >= directory_budget:
                truncated = "directory_limit"
                break
            if time.monotonic() > deadline:
                truncated = "time_limit"
                break
            cid, names, matched, depth = stack.pop()
            visited += 1
            offset = 0
            previous_total = None
            while True:
                if strict and (time.monotonic() > deadline or pages >= 8):
                    truncated = "page_limit"
                    stack.clear()
                    break
                pages += 1
                rows, total = await self._share_snap_page(
                    endpoint, share_code, receive_code, cid, offset,
                )
                if strict and ((previous_total is not None and total!=previous_total) or
                         (total is not None and (offset+len(rows)>total or
                          (len(rows)<100 and offset+len(rows)!=total)))):
                    truncated="incomplete_page"
                    stack.clear()
                    break
                previous_total=total
                for row in rows:
                    name = _share_row_name(row)
                    row_id = _share_row_id(row)
                    if strict:
                        folder=_share_row_is_directory(row)
                        exact=row.get("cid") if folder else row.get("fid")
                        raw_size=next((row.get(k) for k in ("s","size","file_size","fileSize") if k in row),None)
                        aliases = ("cid","category_id") if folder else ("fid","file_id","fileId")
                        parent = row.get("pid") if folder else row.get("cid")
                        if ((parent not in (None,"") and str(parent)!=str(cid))
                            or any(str(row[k]) != str(exact) for k in aliases if row.get(k) not in (None,""))
                            or any(str(row[k]) != name for k in ("n","name","fileName","file_name") if row.get(k) not in (None,""))
                            or (not folder and any(str(row[k]) != str(raw_size) for k in ("s","size","fileSize","file_size") if row.get(k) not in (None,"")))
                            or not re.fullmatch(r"[1-9][0-9]{0,19}",str(exact)) or str(exact)!=row_id or row_id in seen_ids
                            or name in {".",".."} or re.search(r"[\x00-\x1f/\\]",name)
                            or (not folder and (not re.fullmatch(r"[1-9][0-9]{0,15}",str(raw_size))
                                                or _share_row_size(row)!=int(str(raw_size))))):
                            truncated="ambiguous_file"
                            continue
                        seen_ids.add(row_id)
                    if not name or not row_id:
                        truncated = "invalid_row"
                        continue
                    if not _share_row_is_directory(row):
                        files.append({
                            "fileId": row_id,
                            "name": name,
                            "size": _share_row_size(row),
                            "parents": list(names),
                        })
                        continue
                    if row_id in seen_cids:
                        truncated = "duplicate_directory"
                        continue
                    if depth + 1 > self.SHARE_WALK_MAX_DEPTH:
                        truncated = "depth_limit"
                        continue
                    child_matched = matched or bool(names_work and names_work(name))
                    if not child_matched and depth + 1 > self.SHARE_WALK_FREE_DEPTH:
                        continue
                    seen_cids.add(row_id)
                    stack.append((row_id, (*names, name), child_matched, depth + 1))
                if on_progress:
                    on_progress(visited, len(stack))
                if len(files) >= self.SHARE_WALK_MAX_FILES:
                    truncated = truncated or "file_limit"
                    stack.clear()
                    break
                if len(rows) < 100:
                    break
                offset += 100
        return {
            "files": files,
            "directoriesVisited": visited,
            "truncated": truncated,
        }

    async def share_root_names(self, url: str) -> List[str]:
        """分享根目录那一页里，每个条目自己的名字。

        转存本来就要读这一页去拿 file id（``_share_file_ids``），而
        ``share/snap`` 读回来的行既带 id 也带名字——那条路只取了 id，把名字
        扔了。这里读的是同一页、同一个缓存键，60 秒内的第二次读命中缓存，所以
        「转存前先看一眼文件名」对根目录直接摆着文件的分享几乎不额外花钱。

        只读根目录，不往下走：``walk_share`` 每开一个目录就是一次请求、一秒
        间隔，那是「从整包里挑单集」才值得付的价钱。这里要回答的问题小得多
        ——这个包自称是第几季——根目录的名字答不上来就算答不上来，交给人。
        """

        share_code, receive_code = self._share_credentials(url)
        if not share_code:
            raise Pan115ShareUncertainError("无法识别 115 分享码")
        if not receive_code and "#" in url:
            fragment = url.split("#")[-1]
            receive_code = fragment.split("=")[-1] if "=" in fragment else fragment
        rows, _ = await self._share_snap_page(
            self._share_api_base(url), share_code, receive_code, "0", 0,
        )
        names = []
        for row in rows:
            name = _share_row_name(row)
            if name:
                names.append(name)
        return names

    async def share_receive(
        self,
        share_code: str,
        receive_code: str,
        cid: str,
        file_ids: Optional[Sequence[str]] = None,
        *,
        api_base: Optional[str] = None,
    ) -> Dict[str, Any]:
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {
            "share_code": share_code,
            "receive_code": receive_code,
            "cid": cid,
        }
        selected_ids = [str(item).strip() for item in (file_ids or []) if str(item).strip()]
        if selected_ids:
            data["file_id"] = ",".join(selected_ids)
        endpoint = (api_base or "https://webapi.115.com").rstrip("/")
        resp = await self._request(
            "POST", f"{endpoint}/share/receive", data=data, headers=headers,
            kind="write", priority=30,
        )
        r = self._safe_json(resp, "转存")
        normalized = parse_share_receive_response(r)
        from app.services.wash_request_fence import strict_selection
        duplicate_before_fallback = False
        # Match the web client: only send is_check=0 for the bounded
        # duplicate fallback.  Sending it on the initial CDN-folder request
        # can be rejected without creating a provider task.
        if (
            not r.get("state")
            and normalized.get("providerCode") in DUPLICATE_SHARE_ERRNOS
            and selected_ids
            and not strict_selection()
        ):
            duplicate_before_fallback = True
            fallback = dict(data)
            fallback["is_check"] = "0"
            resp = await self._request(
                "POST", f"{endpoint}/share/receive", data=fallback,
                headers=headers, kind="write", priority=30,
            )
            r = self._safe_json(resp, "转存")
            normalized = parse_share_receive_response(r)
        if not r.get("state"):
            if normalized.get("providerCode") in DUPLICATE_SHARE_ERRNOS:
                logger.info("115 share receive reported an already-received share")
                return normalized
            if (
                duplicate_before_fallback
                or normalized.get("providerReceiveId")
                or normalized.get("providerFileRefs")
                or normalized.get("duplicate")
            ):
                raise Pan115ShareUncertainError(
                    "115 拒绝接收，但响应同时包含已有任务或文件证据；请先核对远端结果"
                )
            failure = classify_share_failure(r)
            if failure == "access_code_invalid":
                logger.warning("115 share receive rejected because its access code is invalid")
                raise Pan115AccessCodeError("115 分享访问码无效", receive_rejected=True)
            if failure in {"share_expired", "share_cancelled"}:
                logger.warning("115 share receive rejected because the selected share is unavailable")
                raise Pan115ShareInvalidError("115 分享链接已明确失效或取消", failure, receive_rejected=True)
            code = normalized.get("providerCode") or safe_share_response_code(r)
            suffix = share_failure_suffix(r, code)
            if code in NOT_RECEIVABLE_ERRNOS:
                raise Pan115ShareNotReceivableError(
                    "115 拒绝转存这个分享里的文件"
                    + share_failure_suffix(r, code, quote_detail=True)
                    + "；但同一时刻它仍能列出分享内容，所以链接并没有失效",
                    code,
                )
            if code in RECEIVE_REJECTED_ERRNOS:
                raise Pan115ShareReceiveRejectedError(
                    f"115 分享接收请求被拒绝，未判定分享失效{suffix}", code
                )
            raise Pan115ShareUncertainError(
                f"115 分享接收被拒绝，未明确确认失效{suffix}"
            )
        return normalized

    async def share_receive_status(
        self,
        share_code: str,
        target_cid: str,
        *,
        submitted_at: Optional[str] = None,
        provider_receive_id: Optional[str] = None,
        exact_request: bool = False,
    ) -> Dict[str, Any]:
        """Read the provider receive history for a previously submitted share.

        ``share/receive`` returning ``state=true`` only means that 115 accepted
        the request.  The receive history is the only read-only signal we can
        use to distinguish an accepted request from one that never entered the
        provider queue.  Keep the parser deliberately tolerant because the
        history payload differs between web and app endpoints.  The raw
        response is never returned or persisted.
        """

        from app.services.wash_request_fence import strict_selection

        wash_read = strict_selection()
        headers = self._browser_headers()
        response = await self._request(
            "GET",
            "https://webapi.115.com/history/receive_list",
            params={"offset": "0", "limit": "100" if wash_read else "1150"},
            headers=headers,
            kind="read",
            priority=10,
            cache_key="wash-receive-history" if wash_read else "receive-history",
            bypass_cache=wash_read,
            cache_ttl=30,
            cache_predicate=self._cacheable_business_response,
        )
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return {"found": False, "state": "unknown", "reason": "provider_response_invalid"}
        if not isinstance(payload, dict):
            return {"found": False, "state": "unknown", "reason": "provider_response_invalid"}
        if not payload.get("state"):
            return {"found": False, "state": "unknown", "reason": "provider_rejected"}

        exact_request = exact_request or bool(provider_receive_id) or bool(submitted_at)
        # Only a complete, well-formed empty result may be used as negative evidence.
        # A malformed or truncated response must never enable directory-only recovery.
        container = payload.get("data")
        envelopes = [payload]
        if isinstance(container, dict):
            envelopes.append(container)
        rows = container if isinstance(container, list) else next(
            (obj[k] for obj in reversed(envelopes) for k in ("list", "items", "data")
             if k in obj and not isinstance(obj[k], dict)), None,
        )
        if (payload.get("state") not in (True, 1) or not isinstance(rows, list)
                or any(not isinstance(item, dict) or not item for item in rows)
                or any(("offset" in obj and _nonnegative_provider_int(obj["offset"]) != 0)
                       for obj in envelopes)):
            return {"found": False, "state": "unknown", "reason": "provider_response_invalid"}
        if wash_read and len(rows) > 100:
            return {"found": False, "state": "unknown", "reason": "provider_response_invalid"}
        partial = len(rows) >= (100 if wash_read else 1150) or any(
            (field in obj and _nonnegative_provider_int(obj[field]) != len(rows))
            for obj in envelopes for field in ("count", "total", "total_count")
        )
        if exact_request and partial and not provider_receive_id:
            return {"found": False, "state": "unknown", "reason": "original_request_ambiguous"}
        share_text = str(share_code or "").strip()
        submitted = _parse_provider_timestamp(submitted_at)
        matches = []
        uncertain = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            nested = row.get("data")
            values = (row, nested) if isinstance(nested, dict) else (row,)
            ids = _receive_history_ids(values)
            codes = {str(record[key]) for record in values
                     for key in ("share_code", "shareCode") if record.get(key)}
            share_match = bool(share_text and codes == {share_text})
            provider_id = next(iter(ids), None)
            if exact_request:
                if provider_receive_id and ids and provider_receive_id not in ids:
                    continue
                if not provider_receive_id and codes and share_text not in codes:
                    continue
                if (len(ids) != 1 or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", provider_id or "")
                        or (not share_match and (codes or not provider_receive_id))):
                    uncertain = True
                    continue
            id_match = bool(provider_receive_id and provider_receive_id == provider_id)
            if provider_receive_id and (not id_match or (codes and not share_match)):
                continue
            # A target CID by itself is not enough: many receive records can
            # share the same destination.  Match by provider ID or share
            # code, otherwise the record must remain unconfirmed.
            if not id_match and not share_match:
                continue
            if not id_match and submitted is not None:
                row_time = _provider_row_timestamp(row)
                if row_time is not None and abs((row_time - submitted).total_seconds()) > 1800:
                    continue
            row_time = _provider_row_timestamp(row)
            # A history row's generic id identifies a receive, not its file.
            history = {k: v for k, v in row.items() if k != "id"}
            if isinstance(nested, dict):
                history["data"] = {k: v for k, v in nested.items() if k != "id"}
            normalized = parse_share_receive_response(history)
            if exact_request and not id_match:
                if normalized.get("providerTargetCid") and str(normalized["providerTargetCid"]) != str(target_cid):
                    continue
                if not (submitted and row_time and provider_id and normalized.get("providerTargetCid")):
                    uncertain = True
                    continue
            result = {
                "found": True,
                "state": normalized.get("state") or _provider_receive_state(row),
                "recordAt": row_time.isoformat() if row_time is not None else None,
            }
            if normalized.get("providerProgress") is not None:
                result["providerProgress"] = normalized["providerProgress"]
            if normalized.get("providerTargetCid"):
                result["providerTargetCid"] = normalized["providerTargetCid"]
            if normalized.get("providerCode"):
                result["providerCode"] = normalized["providerCode"]
            if normalized.get("providerFileRefs"):
                result["providerFileRefs"] = normalized["providerFileRefs"]
            if normalized.get("providerMessage"):
                result["providerMessage"] = normalized["providerMessage"]
            if normalized.get("providerNextCheckAt"):
                result["providerNextCheckAt"] = normalized["providerNextCheckAt"]
            if provider_id:
                result["providerReceiveId"] = provider_id
            if not exact_request:
                return result
            matches.append(result)
        if exact_request and (uncertain or len(matches) > 1 or (partial and not matches)):
            return {"found":False, "state":"unknown", "reason":"original_request_ambiguous"}
        if matches:
            return matches[0]
        return {"found": False, "state": "not_found"}

    @staticmethod
    def _share_credentials(url: str) -> tuple[str, str]:
        parsed = safe_urlsplit(url)
        if parsed.scheme.lower() == "code115":
            share_code = (parsed.netloc or parsed.path).strip("/")
        else:
            share_code = parsed.path.split("/s/")[-1].split("/")[0].strip("/")
        query = parse_qs(parsed.query)
        receive_code = next(
            (
                query[key][0]
                for key in ("password", "pwd", "code", "receive_code", "p")
                if query.get(key)
            ),
            "",
        )
        if not receive_code and parsed.fragment:
            receive_code = parsed.fragment.rsplit("=", 1)[-1]
        return share_code, receive_code

    async def validate_share(self, url: str) -> Dict[str, Any]:
        """Read share metadata without receiving or moving any file.

        This answers "can the tree be browsed", which is a weaker question than
        "can the files be received": 115 keeps ``share/snap`` open for shares
        whose ``share/receive`` is refused outright.  A successful return here
        must never be read as proof that a transfer would go through — see
        :class:`Pan115ShareNotReceivableError`.
        """
        share_code, receive_code = self._share_credentials(url)
        if not share_code:
            raise Pan115ShareUncertainError("无法识别 115 分享码")
        headers = self._browser_headers()
        response = await self._request(
            "GET",
            "https://webapi.115.com/share/snap",
            params={
                "share_code": share_code,
                "receive_code": receive_code,
                "cid": "0",
                "offset": "0",
                "limit": "1",
            },
            headers=headers,
            kind="read",
            priority=10,
        )
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            raise Pan115ShareUncertainError("115 分享状态返回格式异常") from exc
        if not isinstance(payload, dict):
            raise Pan115ShareUncertainError("115 分享状态返回格式异常")
        if payload.get("state"):
            return {"state": "ok", "shareCode": share_code}
        failure = classify_share_failure(payload)
        if failure == "access_code_invalid":
            raise Pan115AccessCodeError("115 分享访问码无效")
        if failure in {"share_expired", "share_cancelled"}:
            raise Pan115ShareInvalidError("115 分享链接已明确失效或取消", failure)
        raise Pan115ShareUncertainError("115 未明确确认分享状态，已保留原状态")

    async def share_root_file_ids(self, url: str) -> List[str]:
        share_code, receive_code = self._share_credentials(url)
        return await self._share_file_ids(share_code, receive_code, api_base=self._share_api_base(url))

    async def offload(
        self,
        url: str,
        remote_path: str,
        *,
        target_cid: Optional[str] = None,
        file_ids: Optional[Sequence[str]] = None,
    ):
        # Check if 115 share URL
        parsed = safe_urlsplit(url)
        netloc_lower = parsed.netloc.lower()
        is_code_link = parsed.scheme.lower() == "code115"
        is_115_share = is_code_link or (
            any(d in netloc_lower for d in ["115.com", "115.cn", "115cdn.com", "115p.com", "115cdn.cn", "anxia.com"])
            and "/s/" in parsed.path
        )
        if is_115_share:
            share_code, receive_code = self._share_credentials(url)
            api_base = self._share_api_base(url)
            cid = target_cid or await self.ensure_dir_id(remote_path)
            # A caller that already knows which files it wants has read the
            # share itself; asking 115 for the root listing again would only
            # widen the request back to the whole pack.
            selected = [str(item).strip() for item in (file_ids or []) if str(item).strip()]
            file_ids = selected or await self._share_file_ids(
                share_code, receive_code, api_base=api_base
            )
            receive = await self.share_receive(
                share_code, receive_code, cid, file_ids=file_ids,
                api_base=api_base,
            )
            self.guard.invalidate_cache("receive-history")
            self.invalidate_directory_cache(cid)
            logger.info("115 share transfer response state=%s for CID %s", receive.get("state"), cid)
            return {
                "type": "share", "share_code": share_code, "target_cid": cid,
                "accepted": bool(receive.get("accepted")),
                "duplicate": bool(receive.get("duplicate")),
                "provider_receive_id": receive.get("providerReceiveId"),
                "provider_code": receive.get("providerCode"),
                "provider_state": (
                    "already_received"
                    if receive.get("duplicate")
                    else receive.get("state")
                ),
                "provider_progress": receive.get("providerProgress"),
                "provider_target_cid": receive.get("providerTargetCid"),
                "provider_file_refs": receive.get("providerFileRefs") or [],
                "provider_message": receive.get("providerMessage"),
                "provider_next_check_at": receive.get("providerNextCheckAt"),
            }

        # Regular magnet / offline downurl
        cid = target_cid or await self.ensure_dir_id(remote_path)
        headers = self._apply_cookie({})
        resp = await self._request(
            "POST",
            "https://115.com/web/lixian/?ct=lixian&ac=add_task_url",
            data={"url": url, "wp_path_id": cid}, headers=headers,
            kind="write", priority=30,
        )
        try:
            r = resp.json()
        except (ValueError, TypeError) as exc:
            raise Pan115ShareUncertainError("115 离线任务返回格式异常") from exc
        if not isinstance(r, dict):
            raise Pan115ShareUncertainError("115 离线任务返回格式异常")
        protocol = parsed.scheme.lower() or "url"
        self.guard.invalidate_cache_prefix("offline-page:")
        self.invalidate_directory_cache(cid)
        normalized = parse_offline_response(r, protocol, cid)
        if normalized.get("state") == "failed" or not normalized.get("accepted"):
            code = normalized.get("providerCode") or r.get("errno")
            message = normalized.get("providerMessage") or "115 未接受离线任务"
            adopted = _adopt_existing_offline_task(normalized, url, code, message)
            if adopted is None:
                reason = OFFLINE_PERMANENT_CODES.get(str(code or "").strip())
                if reason:
                    raise Pan115OfflineRejectedError(
                        f"115 不接受这条离线链接（错误码 {code}）：{reason}；"
                        "重新提交同一条链接不会有别的结果，请换一个来源",
                        provider_code=str(code),
                    )
                raise Pan115ShareUncertainError(
                    f"115 离线任务提交失败{f'（错误码 {code}）' if code else ''}：{message}"
                )
            normalized = adopted
        return {
            "type": "offline",
            "protocol": protocol,
            "target_cid": cid,
            "accepted": normalized.get("accepted"),
            "provider_receive_id": normalized.get("providerReceiveId"),
            "provider_code": normalized.get("providerCode"),
            "provider_state": normalized.get("state") or "pending",
            "provider_progress": normalized.get("providerProgress"),
            "provider_target_cid": normalized.get("providerTargetCid") or cid,
            "provider_file_refs": [],
            "provider_message": normalized.get("providerMessage"),
            "provider_next_check_at": normalized.get("providerNextCheckAt"),
        }

    async def _offline_records(self, task_id: str, target_id: str | None, submitted_at: str | None,
                               *, fresh: bool) -> List[Dict[str, Any]]:
        submitted = _parse_provider_timestamp(submitted_at)
        if target_id is not None and submitted is None:
            raise ValueError("原下载缺少提交时间，无法核对产物")
        records = []
        expected_pages = None
        for page in range(1, 21):
            response = await self._request(
                "GET", "https://clouddownload.115.com/",
                params={"ac": "task_lists", "page": str(page), "page_size": "100"},
                headers=self._browser_headers(), kind="read", priority=10,
                cache_key=f"offline-page:{page}", cache_ttl=30, bypass_cache=fresh,
                cache_predicate=self._cacheable_business_response,
            )
            try:
                payload = response.json()
            except (ValueError, TypeError) as exc:
                raise Pan115DirectoryResponseError() from exc
            if not isinstance(payload, dict) or payload.get("state") not in (True, 1):
                raise Pan115DirectoryResponseError()
            tasks = payload.get("tasks")
            pages = _nonnegative_provider_int(payload.get("page_count"))
            current = _nonnegative_provider_int(payload.get("page"))
            if (not fresh and "page_count" not in payload and "page" not in payload
                    and isinstance(tasks, list) and len(tasks) < 100 and page == 1):
                current = pages = 1
            if (not isinstance(tasks, list) or pages is None or current != page
                    or expected_pages not in (None, pages) or (not tasks and page < pages)
                    or (pages < page and (tasks or page != 1))):
                raise Pan115DirectoryError("115 原下载记录分页不完整或已变化")
            expected_pages = pages
            for task in tasks:
                if not isinstance(task, dict):
                    raise Pan115DirectoryResponseError()
                ids = {str(task[k]) for k in ("task_id", "taskId", "offline_id", "offlineId",
                        "info_hash", "infoHash", "hash", "id") if task.get(k)}
                if not task_id or task_id not in ids:
                    continue
                target = _provider_value([task], ("wp_path_id","save_path_id","target_cid","targetCid"))
                created = _parse_provider_timestamp(_provider_value([task],
                    ("add_time","create_time","created_at","createTime","createdAt")))
                if target_id is not None:
                    if target and str(target) != target_id:
                        continue
                    if created and submitted and abs((created-submitted).total_seconds()) > 1800:
                        continue
                    if not target or not created:
                        raise ValueError("115 原下载记录缺少目标目录或提交时间")
                records.append(task)
            if page >= pages:
                return records
        raise ValueError("115 原下载记录超过核对范围，请在下载记录中确认")

    async def offline_task_status(self, task_id: str, *, original_target: str | None = None,
                                  submitted_at: str | None = None) -> Dict[str, Any]:
        try:
            records = await self._offline_records(task_id, original_target, submitted_at, fresh=False)
        except (ValueError, Pan115DirectoryError):
            return {"found": False, "state":"unknown", "reason":"original_request_ambiguous"}
        if not records:
            return {"found":False,"state":"not_found","providerReceiveId":task_id}
        if len(records) != 1:
            return {"found":False,"state":"unknown","reason":"original_request_ambiguous"}
        node = records[0]
        state, _ = _offline_output_status(node.get("status", node.get("state")))
        stamp = _parse_provider_timestamp(node.get("add_time")) or _provider_row_timestamp(node)
        return {
            "found": True, "state": state, "providerReceiveId": task_id,
            "providerProgress": _provider_progress([node]), "providerMessage": _provider_message([node]),
            "providerCode": safe_share_response_code(node), "providerNextCheckAt": _provider_next_check_at([node]),
            "providerFileRefs": _provider_file_refs([node]), "providerTargetCid": original_target,
            "recordAt": stamp.isoformat() if stamp else None,
            "outputId": str(_nonnegative_provider_int(node.get("file_id")) or ""),
            "outputSize": _nonnegative_provider_int(node.get("size")),
        }

    async def offline_task_output(self, task_id: str, target_id: str, submitted_at: str) -> OfflineTaskOutput:
        records = await self._offline_records(task_id, target_id, submitted_at, fresh=True)
        if len(records) != 1:
            raise OfflineTaskReviewError("115 未返回唯一的原下载记录，请先核对原下载")
        record = records[0]
        status, code = _offline_output_status(record.get("status"))
        if status == "pending":
            raise OfflineTaskReviewError("115 原下载仍在进行，尚未确认完成", status, code)
        if status == "failed":
            raise OfflineTaskReviewError("115 报告原下载失败，尚未核实是否有遗留文件", status, code)
        if status != "completed":
            raise OfflineTaskReviewError("115 返回的原下载状态无法识别，未确认完成", status, code)
        file_id = _nonnegative_provider_int(record.get("file_id"))
        size = _nonnegative_provider_int(record.get("size"))
        if not file_id or not size:
            raise OfflineTaskReviewError("115 原下载记录缺少产物 ID 或总大小")
        return OfflineTaskOutput(str(file_id), size)

    async def delete_file_id(self, fid: str, parent_cid: Optional[str] = None):
        """Move one file to the 115 recycle bin.

        115 addresses files by id, not by path -- ``rb/delete`` is the same
        endpoint the web client uses, and it recycles rather than destroys, so
        a dedupe decision stays reversible from 115's own 回收站.
        """

        headers = self._apply_cookie(
            {"Content-Type": "application/x-www-form-urlencoded"}
        )
        data = {"fid[0]": fid, "ignore_warn": "1"}
        if parent_cid:
            data["pid"] = parent_cid
        response = await self._request(
            "POST", "https://webapi.115.com/rb/delete", data=data, headers=headers,
            kind="write", priority=30,
        )
        self._confirm_file_write(response)
        self._forget_stale_recycled()
        self._recycled[str(fid)] = time.monotonic()
        if parent_cid:
            self.invalidate_directory_cache(parent_cid)

    async def share(self, path: str) -> str:
        headers = self._apply_cookie({"Content-Type": "application/json"})
        resp = await self._request(
            "POST", "https://proapi.115.com/share/send", json={"path": path}, headers=headers,
            kind="write", priority=30,
        )
        r = self._safe_json(resp, "创建分享")
        data = r.get("data")
        share_url = data.get("share_url") if isinstance(data, dict) else None
        if not isinstance(share_url, str) or not share_url:
            raise Pan115ShareUncertainError("115 未确认创建分享")
        return share_url

    @staticmethod
    def _capability_from_payload(payload: Any, *, account: bool = False) -> Tuple[str, Optional[str]]:
        """Map a business response to a safe capability state.

        HTTP 200 does not imply that the requested 115 operation is usable;
        the provider frequently returns ``state=false`` with a business code.
        Keep that distinction here and never expose the provider body.
        """
        if not isinstance(payload, dict):
            return "unknown", None
        code = safe_share_response_code(payload)
        state = payload.get("state")
        if state in (True, 1):
            return "ok", code
        message = str(payload.get("message") or payload.get("msg") or payload.get("error") or "")
        if re.search(r"未登录|登录已失效|请重新登录|cookie.{0,6}失效|凭证.{0,6}失效", message, re.I):
            return "invalid", code
        # A false account response is authoritative for credentials.  For
        # individual business endpoints it is only an endpoint-level unknown.
        return ("invalid" if account else "unknown"), code

    async def _probe_request(self, url: str, *, params: Optional[Dict[str, Any]] = None,
                             account: bool = False) -> Tuple[str, Optional[str]]:
        try:
            response = await self._request(
                "GET", url, params=params or {}, headers=self._browser_headers(),
                kind="read", priority=8,
            )
            return self._capability_from_payload(response.json(), account=account)
        except Pan115CredentialError:
            return "invalid", None
        except Pan115CircuitOpenError:
            return "rate_limited", None
        except (httpx.TimeoutException, httpx.NetworkError, Pan115TransientError):
            # 5xx 和「连不上」是同一件事：115 那边现在不行，跟凭证没关系。
            return "network_error", None
        except Pan115PermanentError as exc:
            # 端点被 115 拿掉或改名时长这样。归 unknown 而不是 invalid：
            # 这不是凭证的问题，报成 invalid 会把用户送去重新扫码。
            return "unknown", f"http_{exc.status_code}"
        except Exception as exc:
            # Only retain a stable class/code in the capability record.
            code = safe_share_response_code(exc.args[0]) if exc.args and isinstance(exc.args[0], dict) else None
            return "unknown", code

    async def probe_capabilities(self) -> Dict[str, Any]:
        """Run a bounded, read-only capability probe for this account.

        The share receive endpoint is intentionally never called here.  Its
        capability remains ``unknown`` until a user explicitly starts a real
        transfer test.
        """
        account, account_code = await self._probe_request(
            "https://webapi.115.com/files/index_info", account=True
        )
        if account == "ok":
            self.guard.set_credential_status(True)
        elif account == "invalid":
            self.guard.set_credential_status(False)
        if account == "invalid":
            return {
                "credentialValid": False,
                "loginApp": self.login_app,
                "capabilities": {
                    "account": "invalid", "files": "invalid", "folders": "invalid",
                    "receiveHistory": "invalid", "shareReceive": "unknown",
                },
                "lastErrorCode": account_code,
            }
        files, files_code = await self._probe_request(
            "https://webapi.115.com/files",
            params={"aid": "1", "cid": "0", "show_dir": "1", "limit": "1"},
        )
        if files == "invalid":
            return {
                "credentialValid": False,
                "loginApp": self.login_app,
                "capabilities": {
                    "account": account, "files": "invalid", "folders": "invalid",
                    "receiveHistory": "invalid", "shareReceive": "unknown",
                },
                "lastErrorCode": files_code or account_code,
            }
        folders, folders_code = await self._probe_request(
            "https://webapi.115.com/files",
            params={"cid": "0", "show_dir": "1", "limit": "1"},
        )
        history, history_code = await self._probe_request(
            "https://webapi.115.com/history/receive_list",
            params={"offset": "0", "limit": "1"},
        )
        endpoint_credential_invalid = any(
            state == "invalid" for state in (files, folders, history)
        )
        if endpoint_credential_invalid:
            self.guard.set_credential_status(False)
        return {
            # A provider business error is ``unknown``; only an explicit
            # credential exception is returned as ``invalid`` by the probe.
            "credentialValid": (
                False if account == "invalid" or endpoint_credential_invalid
                else True if account == "ok" else None
            ),
            "loginApp": self.login_app,
            "capabilities": {
                "account": account,
                "files": files,
                "folders": folders,
                "receiveHistory": history,
                "shareReceive": "unknown",
            },
            "lastErrorCode": account_code or files_code or folders_code or history_code,
        }

    async def ping(self) -> bool:
        headers = self._apply_cookie({})
        try:
            resp = await self._request(
                "GET", "https://webapi.115.com/files/index_info", headers=headers,
                timeout=5.0, priority=10, cache_key="ping", cache_ttl=60,
                cache_predicate=self._cacheable_business_response,
            )
            r = resp.json()
            return r.get("state") in (True, 1)
        except Exception as exc:
            logger.error("115 连通性探测失败：%s", safe_error_text(exc))
            return False


def make_drive_client(instance: Dict[str, Any], config_dict: Dict[str, Any], proxy: Optional[str] = None,
                      conn: Optional[sqlite3.Connection] = None):
    kind = instance["kind"]
    if kind == "pan115":
        return Pan115Client(instance["id"], instance["name"], config_dict, proxy, conn)
    else:
        raise ValueError(f"Unknown drive kind: {kind}")

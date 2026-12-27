from __future__ import annotations
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from app.contracts.task_status import task_status_fields
from app.domain import TaskState

# A transfer_job in one of these states will never be polled again, so its
# receive phase has to be terminal too.
TERMINAL_TRANSFER_STATES = frozenset({"completed", "failed"})

# 一组共享同一次转存的任务被重试时，只有领头的那一集立刻可跑。其余各集推迟这
# 么久再醒来，好让领头的先把旧转存作废、建出替换的那一条——worker 是串行的，
# 抢在前面只会撞上还没被取代的失败记录。
SHARED_RETRY_SIBLING_DELAY = timedelta(seconds=120)
# 「115 拒绝转存这个分享」这句结论能替同批任务挡多久。短了省不下几次写操作，
# 长了就把一个后来又能收的分享一直摁在失败上。
SHARED_NOT_RECEIVABLE_WINDOW = timedelta(hours=6)
# 重试这两类失败时，要回到「换个源」而不是「把同一份包再收一次」：115 拒收过的
# 分享再问一遍多半还是拒收；已经完整收在手里、一个文件也对不上的包，再收一次收到
# 的还是同样几个文件。
_RETRY_FROM_SEARCH_CODES = {"share_not_receivable", "file_not_matched", "share_preflight_failed"}


class TransferAlreadySubmittedError(RuntimeError):
    """A receive request for this share is already in flight on this drive."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: Optional[datetime] = None) -> str:
    return (value or utcnow()).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _task_dict(row: sqlite3.Row) -> Dict[str, Any]:
    result = dict(row)
    result.update(task_status_fields(result))
    result["retryable"] = bool(result.get("retryable"))
    return result


RUNNABLE_TASK_STATES = (
    TaskState.PENDING_SEARCH.value,
    TaskState.PENDING_TRANSFER.value,
    TaskState.TRANSFERRING.value,
    TaskState.PENDING_ORGANIZE.value,
    TaskState.PENDING_STRM.value,
    TaskState.PENDING_DELIVERY.value,
    TaskState.AWAITING_DELIVERY.value,
)

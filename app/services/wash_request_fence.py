"""Task-local final authorization after 115 coordinator pacing; never applied to unrelated clients."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from urllib.parse import urlsplit

Fence = Callable[[str, str, str, dict], None]
_current: ContextVar[Fence | None] = ContextVar("wash_exact_request", default=None)


@contextmanager
def scope(guard: Fence) -> Iterator[None]:
    token = _current.set(guard)
    try:
        yield
    finally:
        _current.reset(token)


def check_wash_request(drive: str, method: str, url: str, kwargs: dict) -> None:
    guard = _current.get()
    if guard is not None:
        guard(drive, method, urlsplit(url).path, kwargs)


def capture_wash_request(
    drive: str, method: str, url: str, kwargs: dict
) -> Callable[[], None] | None:
    """Capture caller context before handing work to the persistent account worker.

    ContextVars otherwise belong to whichever unrelated request originally
    created that worker. Both the exact source guard and bound path/CID must
    travel with this one queued operation, never leak to another caller.
    """
    if _current.get() is None:
        return None
    context = copy_context()
    return lambda: context.run(check_wash_request, drive, method, url, kwargs)


def strict_selection() -> bool:
    return _current.get() is not None


# Match the path+CID that list_bound_directory is actually enumerating, not
# merely any previously seen CID; preserve the context across coordinator waits.
_bound: ContextVar[tuple[str, str] | None] = ContextVar("wash_bound_read", default=None)


@contextmanager
def bound_directory(path: str, cid: str) -> Iterator[None]:
    token = _bound.set((path, cid))
    try:
        yield
    finally:
        _bound.reset(token)


def listed_directory() -> tuple[str, str] | None:
    return _bound.get()


# Separate from strict acquisition scope: exact switches may inspect up to
# 200 files in one known directory, but have a hard physical GET budget.
class WashReadBudgetExceeded(RuntimeError):
    """Local policy, not a provider failure."""


_budget: ContextVar[tuple[list[int], Callable[[], None] | None] | None] = ContextVar(
    "wash_member_read_budget", default=None
)


@contextmanager
def read_budget(maximum: int, authorize: Callable[[], None] | None = None) -> Iterator[None]:
    token = _budget.set(([maximum], authorize))
    try:
        yield
    finally:
        _budget.reset(token)


def capture_read_budget(method: str) -> Callable[[], None] | None:
    budget = _budget.get()
    if budget is None or method != "GET":
        return None
    remaining, authorize = budget

    def check():
        if authorize is not None:
            authorize()
        if remaining[0] <= 0:
            raise WashReadBudgetExceeded("换版本轮核对次数已达上限")
        remaining[0] -= 1

    return check

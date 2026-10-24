"""Shared progress timeout and timestamp helpers."""
import asyncio
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

async def _run_with_progress_timeout(
    operation: Callable[[Callable[[int], None]], Awaitable[Any]],
    progress: Callable[[int], None],
    idle_seconds: float,
) -> Any:
    """Stop a stalled sync, while allowing a large channel to keep making progress."""
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(idle_seconds) as guard:
        def report(count: int) -> None:
            guard.reschedule(loop.time() + idle_seconds)
            progress(count)

        return await operation(report)

def _as_datetime(value: Any) -> Optional[datetime]:
    """Read a stored timestamp, treating a naive one as UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

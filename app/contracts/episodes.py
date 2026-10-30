"""A schedule is metadata, not proof that a playable video was released."""

from datetime import date, datetime
from enum import Enum
from zoneinfo import ZoneInfo


class AirState(str, Enum):
    UNKNOWN = "unknown"
    SCHEDULED = "scheduled"
    DUE = "due"


def schedule_state(air_date: str | None, *, today: date | None = None) -> AirState:
    try:
        planned = date.fromisoformat(air_date or "")
    except (TypeError, ValueError):
        return AirState.UNKNOWN
    current = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    return AirState.DUE if planned <= current else AirState.SCHEDULED

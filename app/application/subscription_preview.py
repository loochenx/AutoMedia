"""Read-only estimate for a proposed season scope; never schedules an operation."""

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from app.contracts.api_console import SubscriptionRangePreview
from app.contracts.episodes import AirState, schedule_state


def subscription_range_preview(
    rows: list[dict] | None, present: set[tuple[int, int]] | None,
    season: int, start_episode: int,
) -> SubscriptionRangePreview:
    inventory: Literal["unavailable", "current"] = "unavailable" if present is None else "current"
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    schedule: dict[int, AirState] = {}
    for row in rows or []:
        number = row["episode"]
        if row["season"] != season or number < 1 or number in schedule:
            return SubscriptionRangePreview(scheduleState="unavailable", inventoryState=inventory)
        schedule[number] = schedule_state(row.get("air_date"), today=today)
    if not schedule:
        return SubscriptionRangePreview(scheduleState="unavailable", inventoryState=inventory)

    max_episode = max(schedule)
    scheduled_due = {n for n, state in schedule.items() if state == AirState.DUE}
    partial = len(schedule) != max_episode or AirState.UNKNOWN in schedule.values()
    last_due = max(scheduled_due, default=0)
    # A numeric starting point cannot represent a future episode before a later
    # aired one. Require a continuous confirmed prefix rather than skipping it.
    follow_from = last_due + 1 if not partial and len(scheduled_due) == last_due else None
    scoped_due = {n for n in scheduled_due if n >= start_episode}
    present_count = None if present is None else sum((season, n) in present for n in scoped_due)
    return SubscriptionRangePreview(
        scheduleState="partial" if partial else "known", inventoryState=inventory,
        airedCount=len(scoped_due), presentCount=present_count,
        missingCount=None if present_count is None else len(scoped_due) - present_count,
        followFromEpisode=follow_from,
    )

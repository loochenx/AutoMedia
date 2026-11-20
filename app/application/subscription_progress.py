"""Project subscription scope and schedule against the current inventory."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.contracts.episodes import AirState, schedule_state
from app.domain import series_ended, subscription_includes_episode, subscription_status
from app.pipeline_store_common import parse_iso, utcnow

Episode = tuple[int, int]
SCHEDULE_MAX_AGE = timedelta(days=7)


@dataclass(frozen=True)
class SubscriptionProgress:
    expected: set[Episode]
    present: set[Episode]
    complete: bool

    @property
    def missing(self) -> set[Episode]:
        return self.expected - self.present


def schedule_seasons(manifest: dict | None) -> dict[int, int]:
    return {int(season): int(count) for season, count in json.loads(manifest["season_counts_json"]).items()} if manifest else {}


def subscription_progress(
    subscription: dict, episodes: list[dict], present: set[Episode],
    manifest: dict | None = None, airing_status: str | None = None,
    *, today: date | None = None,
) -> SubscriptionProgress:
    """Use the same expected set for the read model and the dispatch plan."""
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if subscription["kind"] == "movie":
        expected = set() if schedule_state(subscription.get("release_date"), today=today) == AirState.SCHEDULED else {(0, 0)}
        return SubscriptionProgress(expected, present, (0, 0) in present)

    counts = schedule_seasons(manifest)
    season = subscription.get("season")
    scope = {season} if season is not None else {key for key in counts if key > 0}
    scoped = [
        row for row in episodes
        if subscription_includes_episode(subscription, (row["season"], row["episode"]))
        and (not manifest or season is not None or row["season"] in scope)
    ]
    expected = {
        (row["season"], row["episode"]) for row in scoped
        if schedule_state(row["air_date"], today=today) == AirState.DUE
    }
    now = utcnow()
    checked = parse_iso(manifest["fetched_at"]) if manifest else None
    last_aired = manifest["last_aired_season"] if manifest else None
    ended = series_ended((manifest.get("status") if manifest else None) or airing_status)
    completed_scope = ended or (season is not None and last_aired is not None and last_aired > season)
    start = int(subscription.get("start_episode") or 1)
    required = {(key, number) for key in scope for number in range(start, counts.get(key, 0) + 1)}
    fresh = {
        (row["season"], row["episode"]) for row in scoped
        if (stamp := parse_iso(row["fetched_at"])) is not None and now - stamp <= SCHEDULE_MAX_AGE
    }
    complete = bool(
        completed_scope and checked and now - checked <= SCHEDULE_MAX_AGE
        and scope and all(counts.get(key, 0) > 0 for key in scope)
        and required and required <= expected <= fresh and expected <= present
        and all(schedule_state(row["air_date"], today=today) == AirState.DUE for row in scoped)
    )
    return SubscriptionProgress(expected, present, complete)


def progress_status(kind: str, progress: SubscriptionProgress) -> str:
    present = len(progress.present) if kind == "movie" else len(progress.expected & progress.present)
    return subscription_status(kind, present, len(progress.missing), "Ended" if progress.complete else None)

"""Propose bounded numbering segments; never infer an unobserved episode."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

MIN_ANCHORS = 3


@dataclass(frozen=True)
class ReleaseAnchor:
    number: int
    day: date


@dataclass(frozen=True)
class NativeAnchor:
    season: int
    number: int
    day: date
    identity: str


@dataclass(frozen=True)
class NumberingSegment:
    pairs: tuple[tuple[ReleaseAnchor, NativeAnchor], ...]


def suggest_segments(
    releases: list[ReleaseAnchor], native: list[NativeAnchor],
) -> tuple[NumberingSegment, ...]:
    """Review-only date/order proposals. Ambiguity and gaps break a segment.

    A mirror does not contribute a second observation. Two episodes airing on
    the same date do not establish which episode a single release contains.
    No proposals span an unobserved source or target coordinate.
    """
    by_source: dict[int, set[date]] = defaultdict(set)
    for entry in releases:
        if entry.number > 0:
            by_source[entry.number].add(entry.day)
    by_day: dict[date, set[NativeAnchor]] = defaultdict(set)
    for indexed in native:
        if indexed.season > 0 and indexed.number > 0:
            by_day[indexed.day].add(indexed)
    pairs = []
    for number, days in sorted(by_source.items()):
        if len(days) != 1:
            continue
        day = next(iter(days))
        candidates = by_day.get(day, set()) | by_day.get(day-timedelta(days=1), set())
        if len(candidates) == 1:
            pairs.append((ReleaseAnchor(number, day), next(iter(candidates))))

    uses: dict[str, int] = defaultdict(int)
    for _, target in pairs:
        uses[target.identity] += 1
    groups: list[list[tuple[ReleaseAnchor, NativeAnchor]]] = []
    for source, target in pairs:
        if uses[target.identity] != 1:
            continue
        if groups:
            previous, output = groups[-1][-1]
            if (
                source.number == previous.number + 1
                and target.season == output.season
                and target.number == output.number + 1
                and source.day > previous.day
            ):
                groups[-1].append((source, target))
                continue
        groups.append([(source, target)])
    return tuple(NumberingSegment(tuple(group)) for group in groups if len(group) >= MIN_ANCHORS)

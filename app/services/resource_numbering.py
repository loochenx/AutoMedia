"""One projection of source numbering for selection and transfer validation."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from app.contracts.resources import normalize_title
from app.services.resource_parsing import observed_coverage, origin_works
from app.services.season_alias import untranslate


def belongs_to_title(title: str, titles: Sequence[str], blocking: Sequence[Mapping[str, Any]] = ()) -> bool:
    name = normalize_title(title)
    own = max((len(t) for value in titles if (t := normalize_title(value)) and t in name), default=0)
    return bool(own) and not any(len(item["normalized"]) > own and item["normalized"] in name for item in blocking)


def declared_groups(source: Mapping[str, Any], titles: Sequence[str], *, blocking: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    works = origin_works(source.get("structured_works_json"))
    if works:
        return [group for work in works if belongs_to_title(work["title"], titles, blocking) for group in work["coverage"]]
    name = " ".join(str(value) for value in (
        source.get("origin_structured_title", source.get("structured_title")),
        source.get("origin_work_title", source.get("work_title"))) if value)
    if not belongs_to_title(name, titles, blocking):
        return []
    observed = observed_coverage(source.get("observed_coverage_json"))
    if observed:
        return [{"season": s, "episodes": e, "coverageKind": "episode"} for s, e in observed.items()]
    season = source.get("structured_season")
    if season is None:
        return []
    try:
        episodes = [int(n) for n in json.loads(source.get("structured_episodes_json") or "[]") if int(n) > 0]
    except (TypeError, ValueError):
        return []
    kind = source.get("origin_coverage_kind", source.get("coverage_kind"))
    return [{"season": int(season), "episodes": episodes,
             "coverageKind": "season_pack" if kind == "season_pack" else ("episode" if episodes else "season")}]


def source_covers(source: Mapping[str, Any], titles: Sequence[str], aliases: dict,
                  season: int, episode: int, origin_id: str, *, blocking: Sequence[Mapping[str, Any]] = ()) -> bool:
    coordinates = {(season, episode), *untranslate(aliases, season, episode, origin_id=origin_id)}
    return any((int(group["season"]), int(n)) in coordinates
               for group in declared_groups(source, titles, blocking=blocking) for n in group["episodes"])

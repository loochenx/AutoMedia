"""Canonical subscription input, independent of HTTP and player protocols."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class SubscriptionCommand:
    title: str
    tmdb_id: int
    kind: str
    original_title: str | None = None
    season: int | None = None
    category: str | None = None
    aliases: str = ""
    poster_path: str | None = None
    release_date: str | None = None
    first_air_date: str | None = None
    start_episode: int = 1
    resolution: str | None = None
    quality: str | None = None


SubscriptionSourcePreference = Literal["pansou", "rss", "telegram", "torznab"]

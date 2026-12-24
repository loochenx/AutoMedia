"""Immutable provider observations, distinct from approved identity mappings."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from app.contracts.episode_identity import NativeCoordinate

MAX_METADATA_AGE=timedelta(hours=6)


@dataclass(frozen=True)
class ProviderEpisode:
    provider_id: int | None
    native: NativeCoordinate
    title: str | None
    air_date: str | None
    order: int | None = None


@dataclass(frozen=True)
class ProviderSeason:
    season: int
    expected_count: int | None
    episodes: tuple[ProviderEpisode, ...]
    synced_at: str | None
    error: str | None
    raw_count: int | None = None

    @property
    def rows_observed(self) -> bool:
        """Validate the season endpoint independently of the series endpoint's count."""
        return bool(self.error is None and self.synced_at
                    and (self.raw_count is None or self.raw_count == len(self.episodes))
                    and all(e.native.season == self.season for e in self.episodes)
                    and len({e.native for e in self.episodes}) == len(self.episodes))

    @property
    def observed(self) -> bool:
        """A fetched list can be complete even when an identity is unknown."""
        return self.rows_observed and self.expected_count == len(self.episodes)

    @property
    def complete(self) -> bool:
        return (self.observed and all(e.provider_id for e in self.episodes)
                and len({e.provider_id for e in self.episodes}) == len(self.episodes))


@dataclass(frozen=True)
class ProviderSegment:
    provider_id: str | None
    order: int | None
    episodes: tuple[ProviderEpisode, ...]
    raw_count: int | None = None
    name: str | None = None


@dataclass(frozen=True)
class ProviderGroup:
    provider_id: str
    kind: int
    expected_groups: int
    expected_episodes: int
    segments: tuple[ProviderSegment, ...]
    synced_at: str | None
    error: str | None
    name: str | None = None

    @property
    def observed(self) -> bool:
        episodes = [e for segment in self.segments for e in segment.episodes]
        return bool(self.error is None and self.synced_at and len(self.segments) == self.expected_groups
                    and len(episodes) == self.expected_episodes
                    and len({s.provider_id for s in self.segments}) == len(self.segments)
                    and len({s.order for s in self.segments}) == len(self.segments)
                    and all(s.provider_id and s.order is not None and s.order >= 0 for s in self.segments)
                    and all(e.order is not None and e.order >= 0 for e in episodes)
                    and all(s.raw_count is None or s.raw_count == len(s.episodes) for s in self.segments)
                    and all(len({e.order for e in s.episodes}) == len(s.episodes) for s in self.segments)
                    )

    @property
    def complete(self) -> bool:
        return self.observed and all(e.provider_id for s in self.segments for e in s.episodes)

    @property
    def one_to_one(self) -> bool:
        return self.complete and len({e.provider_id for s in self.segments for e in s.episodes}) == sum(len(s.episodes) for s in self.segments)


@dataclass(frozen=True)
class ProviderSnapshot:
    tmdb_id: int
    fetched_at: str
    title: str | None
    first_air_date: str | None
    seasons: tuple[ProviderSeason, ...]
    groups: tuple[ProviderGroup, ...]
    groups_error: str | None
    seasons_known: bool = True

    @property
    def main_coverage_complete(self) -> bool:
        return (self.seasons_known and any(s.season > 0 for s in self.seasons)
                and all(s.observed for s in self.seasons if s.season > 0)
                and self.groups_error is None and all(g.observed for g in self.groups))

    @property
    def special_coverage_complete(self) -> bool:
        return (self.seasons_known and all(s.observed for s in self.seasons if s.season == 0)
                and self.groups_error is None and all(g.observed for g in self.groups))

    @property
    def coverage_complete(self) -> bool:
        return self.main_coverage_complete and self.special_coverage_complete

    @property
    def complete(self) -> bool:
        episodes = [e for season in self.seasons for e in season.episodes]
        return (self.seasons_known and any(s.season > 0 for s in self.seasons) and all(s.complete for s in self.seasons)
                and len({e.provider_id for e in episodes}) == len(episodes)
                and self.groups_error is None and all(group.complete for group in self.groups))

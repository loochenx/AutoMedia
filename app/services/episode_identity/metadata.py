"""Worker-only acquisition. No SQLite connection, identity writes or provider inference."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from app.contracts.episode_identity import EpisodeIdentityError, NativeCoordinate, utc_stamp
from app.contracts.episode_metadata import (
    ProviderEpisode, ProviderGroup, ProviderSeason, ProviderSegment, ProviderSnapshot,
)

MAX_SEASONS = 300
MAX_GROUPS = 100
MAX_EPISODES = 100000


class EpisodeMetadataProvider(Protocol):
    async def media_details(self, media_type: str, tmdb_id: int, *, include_specials: bool = False) -> Mapping[str, object]: ...
    async def season_details(self, tmdb_id: int, season: int) -> Mapping[str, object]: ...
    async def episode_groups(self, tmdb_id: int) -> Sequence[Mapping[str, object]]: ...
    async def episode_group(self, group_id: str) -> Sequence[Mapping[str, object]]: ...


def _integer(value: object, minimum: int = 0) -> int | None:
    return value if type(value) is int and minimum <= value <= 2**63-1 else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _rows(value: object, maximum: int) -> list[Mapping[str, object]]:
    if (not isinstance(value, (list, tuple)) or len(value) > maximum
            or any(not isinstance(row, dict) for row in value)):
        raise EpisodeIdentityError('metadata_rows_invalid_or_oversized')
    return list(value)


def _episode(tmdb_id: int, row: Mapping[str, object], *, group: bool = False) -> ProviderEpisode:
    season, episode = _integer(row.get('season')), _integer(row.get('episode'), 1)
    if season is None or episode is None:
        raise EpisodeIdentityError('metadata_coordinate_invalid')
    return ProviderEpisode(_integer(row.get('id'), 1), NativeCoordinate(tmdb_id, season, episode),
                           _text(row.get('title')), _text(row.get('airDate')),
                           _integer(row.get('order')) if group else None)


async def _episodes(tmdb_id: int, rows: object, budget: int, checkpoint: Callable[[], None],
                    *, group: bool = False) -> tuple[tuple[ProviderEpisode, ...], str | None, int]:
    values = _rows(rows,budget)
    result = []
    error = None
    for offset,row in enumerate(values):
        if offset % 128 == 0:
            checkpoint()
            await asyncio.sleep(0)
        try:
            result.append(_episode(tmdb_id,row,group=group))
        except EpisodeIdentityError:
            error = 'episode_observation_invalid'
    return tuple(result),error,len(values)


async def collect_metadata(provider: EpisodeMetadataProvider, tmdb_id: int,
                           checkpoint: Callable[[], None]) -> ProviderSnapshot:
    """Retain partial results explicitly; no fallback season or date sorting."""
    if type(tmdb_id) is not int or tmdb_id < 1:
        raise EpisodeIdentityError('metadata_tmdb_invalid')
    started = utc_stamp()
    checkpoint()
    details = await provider.media_details('tv', tmdb_id, include_specials=True)
    if _integer(details.get('id'),1) != tmdb_id:
        raise EpisodeIdentityError('metadata_work_changed')
    manifest = _rows(details.get('seasons'), MAX_SEASONS)
    seasons = []
    seen = set()
    budget = MAX_EPISODES
    for row in manifest:
        checkpoint()
        number = _integer(row.get('season'))
        if number is None or number in seen:
            raise EpisodeIdentityError('metadata_season_manifest_invalid')
        seen.add(number)
        count = _integer(row.get('episodeCount')) if row.get('episodeCountKnown') is True else None
        try:
            raw = await provider.season_details(tmdb_id, number)
        except Exception:
            seasons.append(ProviderSeason(number, count, (), None, 'season_sync_failed'))
        else:
            checkpoint()
            try:
                if _integer(raw.get('season')) != number:
                    raise EpisodeIdentityError('metadata_season_changed')
                episodes,error,consumed = await _episodes(tmdb_id,raw.get('episodes'),budget,checkpoint)
                budget -= consumed
                raw_count = _integer(raw.get('rawEpisodeCount')) if 'rawEpisodeCount' in raw else consumed
                if raw_count != consumed or raw.get('episodeRowsComplete') is False:
                    error = error or 'episode_observation_filtered'
                seasons.append(ProviderSeason(number, count, episodes, utc_stamp(), error, raw_count))
            except EpisodeIdentityError:
                seasons.append(ProviderSeason(number, count, (), None, 'season_observation_invalid'))
        checkpoint()
        await asyncio.sleep(0)
    groups: list[ProviderGroup] = []
    groups_error: str | None = None
    checkpoint()
    try:
        catalogs = _rows(await provider.episode_groups(tmdb_id), MAX_GROUPS)
    except Exception:
        catalogs = []
        groups_error = 'group_catalog_sync_failed'
    else:
        groups_error = None
    group_ids = set()
    for row in catalogs:
        checkpoint()
        group_id = _text(row.get('id'))
        kind = _integer(row.get('type'), 1)
        count, episode_count = _integer(row.get('groupCount')), _integer(row.get('episodeCount'))
        if (not group_id or group_id in group_ids or kind not in range(1, 8) or count is None
                or episode_count is None or row.get('countsKnown') is False):
            groups_error = 'group_catalog_invalid'
            break
        assert kind is not None
        group_ids.add(group_id)
        try:
            segment_rows = _rows(await provider.episode_group(group_id), MAX_SEASONS)
        except Exception:
            groups.append(ProviderGroup(group_id, kind, count, episode_count, (), None, 'group_sync_failed',_text(row.get('name'))))
            continue
        segments = []
        error = None
        for raw in segment_rows:
            checkpoint()
            try:
                episodes,episode_error,consumed = await _episodes(tmdb_id,raw.get('episodes'),budget,checkpoint,group=True)
                error = error or episode_error
            except EpisodeIdentityError:
                error = 'group_observation_invalid'
                break
            budget -= consumed
            raw_count = _integer(raw.get('rawEpisodeCount')) if 'rawEpisodeCount' in raw else consumed
            if raw_count != consumed:
                error = error or 'group_observation_filtered'
            segments.append(ProviderSegment(_text(raw.get('id')), _integer(raw.get('providerOrder')), episodes, raw_count,_text(raw.get('name'))))
        groups.append(ProviderGroup(group_id, kind, count, episode_count, tuple(segments), utc_stamp(), error,_text(row.get('name'))))
        checkpoint()
        await asyncio.sleep(0)
    return ProviderSnapshot(tmdb_id, started, _text(details.get('title')), _text(details.get('firstAirDate')),
                            tuple(seasons), tuple(groups), groups_error, details.get('seasonRowsComplete') is not False)

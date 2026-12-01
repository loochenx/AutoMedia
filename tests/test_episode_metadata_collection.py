"""Network collection is bounded, cancelable, and keeps partial facts explicitly."""
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from app.services.episode_identity.metadata import collect_metadata


def provider():
    return SimpleNamespace(
        media_details=AsyncMock(return_value={'id': 229192, 'title': '沧元图', 'seasons': [
            {'season': 1, 'episodeCount': 2, 'episodeCountKnown': True},
            {'season': 0, 'episodeCount': 0, 'episodeCountKnown': True},
        ]}),
        season_details=AsyncMock(side_effect=lambda _tmdb,season: {'season': season, 'episodes': [] if season == 0 else [
            {'id': 555, 'season': 1, 'episode': 3, 'title': '同日', 'airDate': '2020-01-01'},
            {'id': 556, 'season': 1, 'episode': 1, 'title': '同日', 'airDate': '2020-01-01'},
        ]}),
        episode_groups=AsyncMock(return_value=[{'id': 'group', 'type': 7, 'groupCount': 1, 'episodeCount': 2}]),
        episode_group=AsyncMock(return_value=[{'id': 'segment', 'providerOrder': 2, 'episodes': [
            {'id': 555, 'order': 7, 'season': 1, 'episode': 3},
            {'id': 556, 'order': 0, 'season': 1, 'episode': 1},
        ]}]),
    )


def test_collection_preserves_noncontiguous_provider_order_and_s00():
    source = provider()
    result = asyncio.run(collect_metadata(source, 229192, lambda: None))
    assert result.complete
    assert [e.native.episode for e in result.seasons[0].episodes] == [3, 1]
    assert [e.order for e in result.groups[0].segments[0].episodes] == [7, 0]
    assert result.seasons[1].season == 0 and result.seasons[1].complete
    source.media_details.assert_awaited_once_with('tv', 229192, include_specials=True)


def test_failed_season_keeps_other_successes_without_fallback_or_false_completeness():
    source = provider()
    original = source.season_details.side_effect
    def read(tmdb, season):
        if season == 0:
            raise RuntimeError('sensitive-url-is-never-stored')
        return original(tmdb,season)
    source.season_details.side_effect = read
    result = asyncio.run(collect_metadata(source,229192,lambda:None))
    assert not result.complete and result.seasons[0].complete
    assert result.seasons[1].error == 'season_sync_failed'
    assert 'sensitive' not in repr(result)


def test_missing_provider_episode_id_is_not_replaced_by_coordinate_or_title():
    source = provider()
    source.season_details.side_effect = lambda _tmdb,season: {'season':season,'episodes': [] if season == 0 else [
        {'season':1,'episode':1},{'season':1,'episode':2},
    ]}
    result = asyncio.run(collect_metadata(source,229192,lambda:None))
    assert not result.complete and result.seasons[0].episodes[0].provider_id is None


def test_checkpoint_cancellation_is_not_absorbed_by_group_error_handling():
    class JobCancelled(Exception):
        pass
    source = provider()
    def checkpoint():
        if source.episode_groups.await_count:
            raise JobCancelled
    with pytest.raises(JobCancelled):
        asyncio.run(collect_metadata(source,229192,checkpoint))


def test_task_cancellation_propagates_from_provider_await():
    source = provider()
    source.episode_group.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(collect_metadata(source,229192,lambda:None))


def test_group_limit_stops_before_requesting_details():
    source = provider()
    source.episode_groups.return_value = [{}] * 101
    result = asyncio.run(collect_metadata(source,229192,lambda:None))
    assert not result.complete and result.groups_error == 'group_catalog_sync_failed'
    source.episode_group.assert_not_awaited()


def test_invalid_episode_does_not_erase_other_observed_native_ids():
    source=provider()
    source.season_details.side_effect=lambda _tmdb,season:{'season':season,'episodes':[] if season==0 else [
        {'id':555,'season':1,'episode':1},
        {'id':556,'season':1,'episode':0},
        {'id':557,'season':1,'episode':3},
    ]}
    result=asyncio.run(collect_metadata(source,229192,lambda:None))
    assert [e.provider_id for e in result.seasons[0].episodes]==[555,557]
    assert not result.complete and result.seasons[0].error=='episode_observation_invalid'


def test_sdk_filtered_rows_and_missing_manifest_do_not_look_complete():
    source = provider()
    source.media_details.return_value['seasonRowsComplete'] = False
    original = source.season_details.side_effect
    def read(tmdb,season):
        value = original(tmdb,season)
        if season == 1:
            value['rawEpisodeCount'] = 3
        return value
    source.season_details.side_effect = read
    value = asyncio.run(collect_metadata(source,229192,lambda:None))
    assert not value.coverage_complete and not value.complete
    assert len(value.seasons[0].episodes) == 2
    assert value.seasons[0].error == 'episode_observation_filtered'


def test_unknown_group_count_cannot_masquerade_as_complete_empty_catalog():
    source = provider()
    source.episode_groups.return_value[0]['countsKnown'] = False
    value = asyncio.run(collect_metadata(source,229192,lambda:None))
    assert not value.coverage_complete and value.groups_error == 'group_catalog_invalid'

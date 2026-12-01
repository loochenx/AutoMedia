"""Confirmed group ordinals produce rows, not open-ended season offsets."""
from dataclasses import replace

import pytest

from app.contracts.episode_identity import EpisodeIdentityError, NativeCoordinate
from app.contracts.episode_metadata import ProviderEpisode, ProviderGroup, ProviderSegment
from app.services.episode_identity.index_builder import group_entries


def group():
    episodes = (
        ProviderEpisode(1054,NativeCoordinate(229192,1,54),'首集','2020-01-01',0),
        ProviderEpisode(1056,NativeCoordinate(229192,1,56),'同日','2020-01-01',2),
    )
    return ProviderGroup('split',7,1,2,(ProviderSegment('part-two',1,episodes),),'2026-10-30',None)


def test_seasonal_group_maps_s02e01_to_native_s01e54_and_does_not_fill_e02():
    value = group()
    native = {e.provider_id:e.native for e in value.segments[0].episodes}
    entries = group_entries(value,'seasonal',identities={1054:'stable54',1056:'stable56'},native=native)
    assert [(e.season,e.episode,e.episode_id) for e in entries] == [(2,1,'stable54'),(2,3,'stable56')]
    assert native[1054] == NativeCoordinate(229192,1,54)


def test_group_order_is_not_compressed_or_derived_from_air_dates():
    value = group()
    changed = replace(value, segments=(replace(value.segments[0],order=4),))
    native = {e.provider_id:e.native for e in value.segments[0].episodes}
    entries = group_entries(changed,'seasonal',identities={1054:'a',1056:'b'},native=native)
    assert [(e.season,e.episode) for e in entries] == [(5,1),(5,3)]


def test_duplicate_provider_episode_or_unknown_native_coordinate_is_not_assumed_same():
    value = group()
    with pytest.raises(EpisodeIdentityError,match='identity_conflict'):
        group_entries(value,'seasonal',identities={1054:'a',1056:'b'},native={1054:NativeCoordinate(229192,1,55)})
    with pytest.raises(EpisodeIdentityError,match='one_to_one'):
        group_entries(value,'seasonal',identities={1054:'same',1056:'same'},
                      native={e.provider_id:e.native for e in value.segments[0].episodes})


def test_partial_group_cannot_create_entries_or_extrapolate_next_episode():
    with pytest.raises(EpisodeIdentityError,match='not_ready'):
        group_entries(replace(group(),expected_episodes=3),'seasonal',identities={},native={})

"""Build only explicitly observed rows; never fill gaps or extrapolate offsets."""
from collections.abc import Mapping

from app.contracts.episode_identity import EpisodeIdentityError, IndexEntry, NativeCoordinate, Scheme
from app.contracts.episode_metadata import ProviderGroup, ProviderSnapshot


def group_entries(group: ProviderGroup, scheme: Scheme, *, identities: Mapping[int, str],
                  native: Mapping[int, NativeCoordinate]) -> tuple[IndexEntry, ...]:
    if not group.complete or scheme not in ('continuous','seasonal'):
        raise EpisodeIdentityError('group_index_not_ready')
    if not group.one_to_one:
        raise EpisodeIdentityError('group_mapping_requires_independent_content')
    main_segments = [segment for segment in group.segments if any(e.native.season > 0 for e in segment.episodes)]
    if scheme == 'continuous' and len(main_segments) > 1:
        # A per-segment order does not establish a global ordinal.
        raise EpisodeIdentityError('absolute_order_requires_one_segment')
    entries = []
    seen_coordinates = set()
    seen_identities = set()
    for segment in group.segments:
        assert segment.order is not None
        for episode in segment.episodes:
            provider_id = episode.provider_id
            if (provider_id is None or provider_id not in identities
                    or native.get(provider_id) != episode.native or episode.order is None):
                raise EpisodeIdentityError('group_episode_identity_conflict')
            identity = identities[provider_id]
            season = 0 if episode.native.season == 0 else 1 if scheme == 'continuous' else segment.order + 1
            number = episode.native.episode if season == 0 else episode.order + 1
            coordinate = (season,number)
            if coordinate in seen_coordinates or identity in seen_identities:
                raise EpisodeIdentityError('group_episode_mapping_not_one_to_one')
            seen_coordinates.add(coordinate); seen_identities.add(identity)
            entries.append(IndexEntry(scheme,season,number,identity))
    return tuple(entries)


def native_entries(snapshot: ProviderSnapshot, *, identities: Mapping[int, str],
                   scheme: Scheme) -> tuple[IndexEntry, ...]:
    """Native positive evidence only; flattening multiple seasons needs a group."""
    if scheme not in ('continuous','seasonal'):
        raise EpisodeIdentityError('index_scheme_invalid')
    main = [season for season in snapshot.seasons if season.season > 0]
    if scheme == 'continuous' and (len(main) != 1 or main[0].season != 1):
        raise EpisodeIdentityError('continuous_order_requires_explicit_group')
    result = []
    for season in snapshot.seasons:
        if not season.complete:
            continue
        for episode in season.episodes:
            if episode.provider_id not in identities:
                raise EpisodeIdentityError('native_episode_identity_missing')
            assert episode.provider_id is not None
            result.append(IndexEntry(scheme,episode.native.season,episode.native.episode,
                                     identities[episode.provider_id]))
    return tuple(result)

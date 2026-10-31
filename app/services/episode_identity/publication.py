"""Atomically publish observed facts and finite numbering variants, never offsets.

The caller supplies a write transaction on its own connection. The entire cache
head, alias reconciliation, variant snapshot and publication commit together.
There is no network access or transaction commit in this module.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, IndexEntry, NativeCoordinate, Scheme, utc_stamp
from app.contracts.episode_metadata import ProviderSnapshot
from .metadata_store import EpisodeMetadataStore
from .store import EpisodeIdentityStore, identity_id

MAX_PUBLISHED_OBSERVATION_BYTES=16*1024*1024
MAX_PUBLISHED_VARIANTS=100000


@dataclass(frozen=True)
class VariantRow:
    variant: str
    scheme: Scheme
    season: int
    episode: int
    episode_id: str | None
    reason: str | None = None


def _reconcile(conn: sqlite3.Connection, series: str, observations: dict[int, ProviderSnapshot],
               observation_ids: dict[int, str]) -> dict[NativeCoordinate, str]:
    """Keep old identities; a changed provider ID is a conflict, not a new name."""
    aliases = {NativeCoordinate(r['tmdb_id'],r['season'],r['episode']): dict(r) for r in conn.execute(
        '''SELECT a.* FROM episode_external_alias a JOIN episode_external_series s ON s.tmdb_id=a.tmdb_id
           WHERE s.series_id=?''',(series,))}
    episodes = [e for value in observations.values() for season in value.seasons
                for e in season.episodes if e.native.season == season.season]
    coordinates = Counter(e.native for e in episodes)
    providers = Counter(e.provider_id for e in episodes if e.provider_id is not None)
    # Sharing across native namespaces is possible only inside a work whose
    # membership was explicitly associated. Across unrelated works, keep the
    # conflict instead of silently choosing a primary TMDB.
    provider_owner: dict[int,list[sqlite3.Row]] = {}
    provider_ids = list(providers)
    for offset in range(0,len(provider_ids),400):
        batch = provider_ids[offset:offset+400]
        placeholders = ','.join('?' for _ in batch)
        for row in conn.execute(f"""SELECT a.*,e.series_id FROM episode_external_alias a
            JOIN episode_external_series e ON e.tmdb_id=a.tmdb_id
            WHERE a.state='active' AND a.tmdb_episode_id IN ({placeholders})""",batch):
            provider_owner.setdefault(row['tmdb_episode_id'],[]).append(row)
    observed_namespaces=Counter((e.provider_id,e.native.tmdb_id) for e in episodes if e.provider_id is not None)
    duplicate_providers={identifier for (identifier,_),count in observed_namespaces.items() if count>1}
    provider_kinds: dict[int,set[bool]]={}
    for episode in episodes:
        if episode.provider_id is not None:provider_kinds.setdefault(episode.provider_id,set()).add(episode.native.season==0)
    shared={}
    for provider in providers:
        owners=provider_owner.get(provider,[])
        identifiers={row['episode_id'] for row in owners}
        if (any(row['series_id']!=series for row in owners) or len(identifiers)>1
                or provider in duplicate_providers or len(provider_kinds[provider]|{row['season']==0 for row in owners})>1):
            continue
        if identifiers:shared[provider]=next(iter(identifiers))
        elif providers[provider]>1:shared[provider]=identity_id('provider',f'{series}:{provider}')
    now = utc_stamp()
    identities, inserts, updates, issues = [], [], [], []
    created_ids=set()
    existing_ids={row['id'] for row in conn.execute('SELECT id FROM episode_identity WHERE series_id=?',(series,))}
    result: dict[NativeCoordinate,str] = {}
    for episode in episodes:
        coord = episode.native
        prior = aliases.get(coord)
        reason = None
        if coordinates[coord] != 1:
            reason = 'native_coordinate_observed_twice'
        elif episode.provider_id is None:
            reason = 'provider_episode_id_missing'
        elif ((providers[episode.provider_id]>1 or provider_owner.get(episode.provider_id))
              and episode.provider_id not in shared):
            reason = 'provider_episode_coordinate_conflict'
        elif prior and (prior['state'] == 'conflict' or prior['tmdb_episode_id'] not in (None,episode.provider_id)):
            reason = 'native_provider_identity_changed'
        if reason:
            issues.append((coord.tmdb_id,coord.season,coord.episode,series,observation_ids[coord.tmdb_id],
                           prior['episode_id'] if prior else None,reason,now))
            if prior and prior['state'] != 'conflict' and reason != 'provider_episode_id_missing':
                updates.append(('conflict',prior['tmdb_episode_id'],now,coord.tmdb_id,coord.season,coord.episode))
            continue
        assert episode.provider_id is not None
        identifier = prior['episode_id'] if prior else shared.get(episode.provider_id) or identity_id('native',f'{coord.tmdb_id}:{coord.season}:{coord.episode}')
        if episode.provider_id in shared and identifier!=shared[episode.provider_id]:
            issues.append((coord.tmdb_id,coord.season,coord.episode,series,observation_ids[coord.tmdb_id],identifier,'provider_episode_requires_explicit_relink',now))
            continue
        result[coord] = identifier
        if prior:
            if prior['state'] != 'active' or prior['tmdb_episode_id'] != episode.provider_id:
                updates.append(('active',episode.provider_id,now,coord.tmdb_id,coord.season,coord.episode))
        else:
            if identifier not in created_ids and identifier not in existing_ids:
                identities.append((identifier,series,'special' if coord.season == 0 else 'main',now));created_ids.add(identifier)
            inserts.append((coord.tmdb_id,coord.season,coord.episode,episode.provider_id,identifier,
                'external_id' if identifier in existing_ids or providers[episode.provider_id]>1 else 'native',now))
    # Only a complete list can prove absence; partial lists retain old aliases.
    present = {e.native for e in episodes}
    for value in observations.values():
        complete_seasons = {s.season for s in value.seasons if s.observed}
        for coord,prior in aliases.items():
            if (coord.tmdb_id == value.tmdb_id and coord.season in complete_seasons
                    and coord not in present and prior['state'] == 'active'):
                updates.append(('withdrawn',prior['tmdb_episode_id'],now,coord.tmdb_id,coord.season,coord.episode))
    conn.executemany('INSERT INTO episode_identity VALUES(?,?,?,?)',identities)
    conn.executemany("INSERT INTO episode_external_alias VALUES(?,?,?,?,?,'active',?,?)",inserts)
    conn.executemany('''UPDATE episode_external_alias SET state=?,tmdb_episode_id=?,updated_at=?
                        WHERE tmdb_id=? AND season=? AND episode=?''',updates)
    conn.executemany('''INSERT INTO episode_mapping_issue
        (tmdb_id,season,episode,series_id,observation_id,previous_episode_id,error_code,state,revision,updated_at)
        VALUES(?,?,?,?,?,?,?,'open',1,?) ON CONFLICT(tmdb_id,season,episode) DO UPDATE SET
        observation_id=excluded.observation_id,error_code=excluded.error_code,state='open',
        revision=episode_mapping_issue.revision+1,updated_at=excluded.updated_at''',issues)
    conn.executemany('''UPDATE episode_mapping_issue SET state='resolved',revision=revision+1,updated_at=?
        WHERE tmdb_id=? AND season=? AND episode=? AND state='open' AND error_code='provider_episode_id_missing' ''',
        [(now,c.tmdb_id,c.season,c.episode) for c in result])
    return result


def _variants(value: ProviderSnapshot, identities: dict[NativeCoordinate,str]) -> list[VariantRow]:
    rows = []
    native_by_coordinate = {e.native:e for s in value.seasons for e in s.episodes if e.native.season == s.season}
    main = [s for s in value.seasons if s.season > 0]
    schemes: tuple[Scheme,...] = ('continuous','seasonal')
    for scheme in schemes:
        if scheme == 'continuous' and (len(main) != 1 or main[0].season != 1):
            continue
        for part in value.seasons:
            for episode in part.episodes:
                if episode.native.season != part.season:
                    continue
                identifier = identities.get(episode.native)
                rows.append(VariantRow(f'native:{value.tmdb_id}',scheme,part.season,episode.native.episode,
                                       identifier,None if identifier else 'native_identity_pending'))
    for group in value.groups:
        if not group.observed:
            continue
        scheme = 'continuous' if group.kind == 2 else 'seasonal'
        main_segments = [s for s in group.segments if any(e.native.season > 0 for e in s.episodes)]
        if scheme == 'continuous' and len(main_segments) > 1:
            continue
        repeated = Counter(e.provider_id for s in group.segments for e in s.episodes if e.provider_id is not None)
        special_orders = {s.order for s in group.segments if s.episodes and all(e.native.season == 0 for e in s.episodes)}
        alternative = bool(main_segments) and any(e.native.season == 0 for s in group.segments for e in s.episodes)
        raw_rows, main_rows = [], []
        for segment in group.segments:
            assert segment.order is not None
            special_episode_orders = {e.order for e in segment.episodes if e.native.season == 0 and e.order is not None}
            for episode in segment.episodes:
                assert episode.order is not None
                season = 0 if episode.native.season == 0 else 1 if scheme == 'continuous' else segment.order + 1
                number = episode.native.episode if season == 0 else episode.order + 1
                identity = identities.get(episode.native)
                native_match = native_by_coordinate.get(episode.native)
                if (episode.provider_id is None or repeated[episode.provider_id] != 1 or native_match is None
                        or native_match.provider_id != episode.provider_id):
                    identity = None
                reason = None if identity else 'group_episode_identity_pending'
                raw_rows.append(VariantRow('group:'+group.provider_id,scheme,season,number,identity,reason))
                if not alternative:
                    continue
                # Specials may occupy raw ordinals. Retain both finite source
                # interpretations instead of silently assuming they consume a
                # main season/episode. Only observed S00 rows are subtracted;
                # gaps and future episodes are never filled or extrapolated.
                main_season = season
                main_number = number
                if season > 0:
                    if scheme == 'seasonal':
                        main_season -= sum(1 for order in special_orders if order is not None and order < segment.order)
                    main_number -= sum(1 for order in special_episode_orders if order < episode.order)
                main_rows.append(VariantRow('normalized-group:'+group.provider_id,scheme,main_season,main_number,identity,reason))
        rows.extend(raw_rows)
        if alternative and any((a.season,a.episode)!=(b.season,b.episode) for a,b in zip(raw_rows,main_rows,strict=True)):
            rows.extend(main_rows)
    return rows


def publish_observations(conn: sqlite3.Connection, tmdb_id: int) -> str:
    """Publish all currently cached member observations, including partial facts."""
    store = EpisodeIdentityStore(conn)
    with store.write():
        series = store.register_series(tmdb_id)
        owner = conn.execute('SELECT * FROM episode_series WHERE id=?',(series,)).fetchone()
        assert owner is not None
        members = [r['tmdb_id'] for r in conn.execute('SELECT tmdb_id FROM episode_external_series WHERE series_id=? ORDER BY tmdb_id',(series,))]
        total=conn.execute('''SELECT COALESCE(sum(length(CAST(p.observation_json AS BLOB))),0) FROM episode_external_series e
            JOIN episode_provider_head h ON h.tmdb_id=e.tmdb_id JOIN episode_provider_snapshot p ON p.id=h.snapshot_id
            WHERE e.series_id=?''',(series,)).fetchone()[0]
        if total>MAX_PUBLISHED_OBSERVATION_BYTES:raise EpisodeIdentityError('provider_publication_limit')
        observations, identifiers, sources = {}, {}, []
        for member in members:
            cached = EpisodeMetadataStore(conn).current(member)
            if cached is None:
                sources.append({'tmdbId':member,'observationId':None,
                                'mainCoverageComplete':False,'specialCoverageComplete':False})
                continue
            head = conn.execute('SELECT snapshot_id FROM episode_provider_head WHERE tmdb_id=?',(member,)).fetchone()
            assert head is not None
            identifiers[member] = head['snapshot_id']
            observations[member] = cached[1]
            sources.append({'tmdbId':member,'observationId':head['snapshot_id'],
                            'mainCoverageComplete':cached[1].main_coverage_complete,
                            'specialCoverageComplete':cached[1].special_coverage_complete})
        if not observations:
            raise EpisodeIdentityError('provider_observation_required')
        identities = _reconcile(conn,series,observations,identifiers)
        rows: list[VariantRow]=[];variant_owners: set[tuple[str,int]]=set()
        for value in observations.values():
            batch=_variants(value,identities)
            if len(rows)+len(batch)>MAX_PUBLISHED_VARIANTS:raise EpisodeIdentityError('provider_publication_limit')
            rows.extend(batch);variant_owners.update((row.variant,value.tmdb_id) for row in batch)
        # Duplicate coordinates in a provider variant remain explicitly pending.
        buckets: dict[tuple[str,Scheme,int,int],list[VariantRow]] = defaultdict(list)
        for row in rows:
            buckets[row.variant,row.scheme,row.season,row.episode].append(row)
        unique = [values[0] if len(values) == 1 else VariantRow(*key,None,'variant_coordinate_conflict')
                  for key,values in buckets.items()]
        consensus: dict[tuple[Scheme,int,int],set[str | None]] = defaultdict(set)
        for row in unique:
            consensus[row.scheme,row.season,row.episode].add(row.episode_id)
        chosen = [(key,next(iter(targets))) for key,targets in consensus.items() if len(targets) == 1 and None not in targets]
        occurrences = Counter((key[0],target) for key,target in chosen)
        entries = [IndexEntry(*key,target) for key,target in chosen if target is not None and occurrences[key[0],target] == 1]
        manifest = {'schema':2,'sources':sources,'continuousComplete':False,'seasonalComplete':False}
        snapshot = store.publish(series,owner['revision'],entries,manifest=manifest,
                                 fetched_at=min(value.fetched_at for value in observations.values()))
        conn.executemany('INSERT INTO episode_index_variant VALUES(?,?,?,?,?,?,?)',
                         [(snapshot,row.variant,row.scheme,row.season,row.episode,row.episode_id,row.reason) for row in unique])
        conn.executemany('INSERT INTO episode_index_variant_owner VALUES(?,?,?)',[(snapshot,variant,tmdb) for variant,tmdb in variant_owners])
        conn.execute('INSERT INTO episode_index_derivation VALUES(?,1)',(snapshot,))
        store.record_event(series,'provider_index_published',{'snapshotId':snapshot,'observations':identifiers})
        return snapshot

"""Batch resolution of finite provider variants; caller holds the read snapshot."""
from __future__ import annotations

import sqlite3
from datetime import datetime,timedelta

from app.contracts.episode_identity import CoordinateQuery, EpisodeMatch, NativeCoordinate, ResolutionStatus, SourceClaim
from app.contracts.episode_metadata import MAX_METADATA_AGE


def resolve_variants(conn: sqlite3.Connection, claim: SourceClaim | CoordinateQuery, snapshot: sqlite3.Row,
                     manifest: dict, *, primary: int, members: set[int], now: datetime
                     ) -> tuple[ResolutionStatus,str,tuple[EpisodeMatch,...]]:
    sources = manifest.get('sources')
    heads = {r['tmdb_id']:r for r in conn.execute('''SELECT h.*,p.fetched_at FROM episode_provider_head h
        JOIN episode_provider_snapshot p ON p.id=h.snapshot_id
        JOIN episode_external_series e ON e.tmdb_id=h.tmdb_id WHERE e.series_id=?''',(claim.series_id,))}
    if (not isinstance(sources,list) or any(not isinstance(s,dict) for s in sources)
            or len(sources)!=len(members) or {s.get('tmdbId') for s in sources}!=members
            or any(s.get('observationId')!=(heads[s['tmdbId']]['snapshot_id'] if s['tmdbId'] in heads else None) for s in sources)):
        return ResolutionStatus.INCOMPLETE,'metadata_publication_pending',()
    rows = conn.execute('SELECT * FROM episode_index_variant WHERE snapshot_id=?',(snapshot['id'],)).fetchall()
    known_seasons = {r['season'] for r in rows if r['scheme']=='seasonal' and r['season']>0}
    def applies(row: sqlite3.Row) -> bool:
        if claim.mode == 'native':
            if row['variant_id'] != f'native:{claim.source_tmdb_id or primary}' or row['scheme'] != 'seasonal':return False
        elif claim.mode != 'auto' and row['scheme'] != claim.mode:return False
        if claim.variant_id is not None and row['variant_id'] != claim.variant_id:return False
        if claim.season == 0:return row['season'] == 0
        if row['season'] == 0:return False
        if row['scheme'] == 'continuous':
            return claim.mode == 'continuous' or claim.season is None or claim.season == 1 or claim.season in known_seasons
        return claim.season is None or row['season'] == claim.season
    fresh_namespaces=set()
    for tmdb,head in heads.items():
        fetched=datetime.fromisoformat(head['fetched_at'])
        if fetched.tzinfo is not None and timedelta(0)<=now-fetched<=MAX_METADATA_AGE:fresh_namespaces.add(tmdb)
    related=members
    dependency_failures: dict[int,str]={}
    if claim.mode=='native':related={primary,claim.source_tmdb_id or primary}
    elif claim.variant_id is not None:
        owners={r['tmdb_id'] for r in conn.execute('SELECT tmdb_id FROM episode_index_variant_owner WHERE snapshot_id=? AND variant_id=?',
            (snapshot['id'],claim.variant_id))}
        if not owners:return ResolutionStatus.INCOMPLETE,'index_variant_dependencies_pending',()
        related={primary,*owners}
    elif claim.mode!='auto':
        numbers=set(claim.episodes)
        contributing: dict[int,set[str]]={number:set() for number in numbers}
        for row in rows:
            if row['episode'] in numbers and applies(row):contributing[row['episode']].add(row['variant_id'])
        owners_by_variant: dict[str,set[int]]={}
        for row in conn.execute('SELECT variant_id,tmdb_id FROM episode_index_variant_owner WHERE snapshot_id=?',(snapshot['id'],)):
            owners_by_variant.setdefault(row['variant_id'],set()).add(row['tmdb_id'])
        for number,variants in contributing.items():
            if any(variant not in owners_by_variant for variant in variants):
                dependency_failures[number]='index_variant_dependencies_pending'
            elif any(not owners_by_variant[variant]<=fresh_namespaces for variant in variants):
                dependency_failures[number]='metadata_incomplete_or_stale'
        related={primary}
    scope = 'specialCoverageComplete' if claim.season == 0 else 'mainCoverageComplete'
    if not related<=fresh_namespaces or claim.mode == 'auto' and not all(s.get(scope) is True for s in sources):
        return ResolutionStatus.INCOMPLETE,'metadata_incomplete_or_stale',()
    native = conn.execute('''SELECT a.* FROM episode_external_alias a JOIN episode_identity e ON e.id=a.episode_id
        WHERE e.series_id=? AND a.tmdb_id=? AND a.state='active' ''',(claim.series_id,primary)).fetchall()
    outputs: dict[str,list[NativeCoordinate]] = {}
    for row in native:
        outputs.setdefault(row['episode_id'],[]).append(NativeCoordinate(primary,row['season'],row['episode']))
    by_number: dict[int,set[str]] = {}
    pending: set[int] = set()
    for row in rows:
        if not applies(row):continue
        if row['episode_id'] is None:
            pending.add(row['episode'])
        else:
            by_number.setdefault(row['episode'],set()).add(row['episode_id'])
    matches = []
    for number in claim.episodes:
        targets = tuple(sorted(by_number.get(number,set())))
        candidates = outputs.get(targets[0],[]) if len(targets) == 1 else []
        output = candidates[0] if len(candidates) == 1 else None
        matches.append(EpisodeMatch(number,targets,output,dependency_failures.get(number) or ('episode_mapping_pending' if number in pending else None)))
    result = tuple(matches)
    if any(m.reason for m in matches):
        return ResolutionStatus.INCOMPLETE,next(m.reason for m in matches if m.reason is not None),result
    if any(len(m.episode_ids)>1 for m in matches):
        return ResolutionStatus.AMBIGUOUS,'multiple_episode_identities',result
    if any(not m.episode_ids for m in matches):
        return ResolutionStatus.CONFLICT,'episode_not_indexed',result
    if any(m.output is None for m in matches):
        return ResolutionStatus.CONFLICT,'native_output_coordinate_missing',result
    return ResolutionStatus.RESOLVED,'resolved',result

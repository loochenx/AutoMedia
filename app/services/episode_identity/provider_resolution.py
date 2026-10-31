"""Batch resolution of finite provider variants; caller holds the read snapshot."""
from __future__ import annotations

import sqlite3

from app.contracts.episode_identity import CoordinateQuery, EpisodeMatch, NativeCoordinate, ResolutionStatus, SourceClaim


def resolve_variants(conn: sqlite3.Connection, claim: SourceClaim | CoordinateQuery, snapshot: sqlite3.Row,
                     manifest: dict, *, primary: int, members: set[int], fresh: bool
                     ) -> tuple[ResolutionStatus,str,tuple[EpisodeMatch,...]]:
    sources = manifest.get('sources')
    heads = {r['tmdb_id']:r['snapshot_id'] for r in conn.execute('''SELECT h.* FROM episode_provider_head h
        JOIN episode_external_series e ON e.tmdb_id=h.tmdb_id WHERE e.series_id=?''',(claim.series_id,))}
    if (not isinstance(sources,list) or any(not isinstance(s,dict) for s in sources)
            or len(sources)!=len(members) or {s.get('tmdbId') for s in sources}!=members
            or any(s.get('observationId')!=heads.get(s['tmdbId']) for s in sources)):
        return ResolutionStatus.INCOMPLETE,'metadata_publication_pending',()
    scope = 'specialCoverageComplete' if claim.season == 0 else 'mainCoverageComplete'
    if claim.mode == 'auto' and (not fresh or not all(s.get(scope) is True for s in sources)):
        return ResolutionStatus.INCOMPLETE,'metadata_incomplete_or_stale',()
    rows = conn.execute('SELECT * FROM episode_index_variant WHERE snapshot_id=?',(snapshot['id'],)).fetchall()
    native = conn.execute('''SELECT a.* FROM episode_external_alias a JOIN episode_identity e ON e.id=a.episode_id
        WHERE e.series_id=? AND a.tmdb_id=? AND a.state='active' ''',(claim.series_id,primary)).fetchall()
    outputs: dict[str,list[NativeCoordinate]] = {}
    for row in native:
        outputs.setdefault(row['episode_id'],[]).append(NativeCoordinate(primary,row['season'],row['episode']))
    known_seasons = {r['season'] for r in rows if r['scheme']=='seasonal' and r['season']>0}
    by_number: dict[int,set[str]] = {}
    pending: set[int] = set()
    for row in rows:
        if claim.mode == 'native':
            if row['variant_id'] != f'native:{claim.source_tmdb_id or primary}' or row['scheme'] != 'seasonal':
                continue
        elif claim.mode != 'auto' and row['scheme'] != claim.mode:
            continue
        if claim.variant_id is not None and row['variant_id'] != claim.variant_id:
            continue
        if claim.season == 0:
            applies = row['season'] == 0
        elif row['season'] == 0:
            applies = False
        elif row['scheme'] == 'continuous':
            applies = claim.mode == 'continuous' or claim.season is None or claim.season == 1 or claim.season in known_seasons
        else:
            applies = claim.season is None or row['season'] == claim.season
        if not applies:
            continue
        if row['episode_id'] is None:
            pending.add(row['episode'])
        else:
            by_number.setdefault(row['episode'],set()).add(row['episode_id'])
    matches = []
    for number in claim.episodes:
        targets = tuple(sorted(by_number.get(number,set())))
        candidates = outputs.get(targets[0],[]) if len(targets) == 1 else []
        output = candidates[0] if len(candidates) == 1 else None
        matches.append(EpisodeMatch(number,targets,output,'episode_mapping_pending' if number in pending else None))
    result = tuple(matches)
    if any(len(m.episode_ids)>1 for m in matches):
        return ResolutionStatus.AMBIGUOUS,'multiple_episode_identities',result
    if any(m.reason for m in matches):
        return ResolutionStatus.INCOMPLETE,'episode_mapping_pending',result
    if any(not m.episode_ids for m in matches):
        return ResolutionStatus.CONFLICT,'episode_not_indexed',result
    if any(m.output is None for m in matches):
        return ResolutionStatus.CONFLICT,'native_output_coordinate_missing',result
    return ResolutionStatus.RESOLVED,'resolved',result

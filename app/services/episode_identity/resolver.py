"""Read-only deterministic numbering; no dates guessed and no provider access."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3

from app.contracts.episode_identity import (
    EpisodeIdentityError, EpisodeMatch, Resolution, ResolutionStatus, SourceClaim, NativeCoordinate, digest, resolution_dependency,
)
from app.services.episode_evidence import origin_fingerprint
from app.services.resource_parsing import PARSER_VERSION
from .store import EpisodeIdentityStore, coverage_complete

MAX_METADATA_AGE = timedelta(hours=6)


def source_fingerprint(conn: sqlite3.Connection, origin_id: str) -> str | None:
    row = conn.execute("""SELECT o.*,i.share_url,i.permanent_state FROM resource_origin o
        JOIN resource_item i ON i.id=o.resource_id WHERE o.id=? AND o.enabled=1 AND o.parser_version=?""",
        (origin_id,PARSER_VERSION)).fetchone()
    if row is None or row['permanent_state']:
        return None
    value=dict(row)
    if value.get('stale_at'):
        try:
            expires=datetime.fromisoformat(value['stale_at'].replace('Z','+00:00'))
            if expires.tzinfo is None or expires<=datetime.now(timezone.utc):
                return None
        except (ValueError,TypeError):
            return None
    return digest([origin_fingerprint(value),value['resource_id'],value['share_url'],
                   value.get('transfer_type'),value.get('stale_at'),value.get('structured_kind'),value.get('coverage_kind')])


class EpisodeResolver:
    def __init__(self, conn: sqlite3.Connection):
        self.conn=conn
        self.store=EpisodeIdentityStore(conn)

    def resolve(self, claim: SourceClaim, *, now: datetime | None = None) -> Resolution:
        if not self.conn.in_transaction:
            raise RuntimeError('episode_identity_requires_read_snapshot')
        now=now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise EpisodeIdentityError('resolution_time_naive')
        series=self.conn.execute('SELECT * FROM episode_series WHERE id=?',(claim.series_id,)).fetchone()
        snapshot=self.conn.execute("SELECT * FROM episode_index_snapshot WHERE id=? AND series_id=? AND revision=? AND state='published'",
                                   (series['active_snapshot_id'],claim.series_id,series['revision'])).fetchone() if series else None
        reason='resolved';status=ResolutionStatus.RESOLVED
        if claim.excluded:
            status=ResolutionStatus.EXCLUDED;reason='source_excluded'
        elif source_fingerprint(self.conn,claim.origin_id)!=claim.source_sha256:
            status=ResolutionStatus.CONFLICT;reason='source_changed'
        elif series is None or not series['primary_tmdb_id']:
            status=ResolutionStatus.CONFLICT;reason='primary_tmdb_required'
        elif snapshot is None:
            status=ResolutionStatus.INCOMPLETE;reason='index_not_ready'
        if status==ResolutionStatus.RESOLVED and claim.source_tmdb_id is not None:
            member=self.conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(claim.source_tmdb_id,)).fetchone()
            if not member or member['series_id']!=claim.series_id:
                status=ResolutionStatus.CONFLICT;reason='native_namespace_not_confirmed'
        if status!=ResolutionStatus.RESOLVED:
            return self._result(claim,status,reason,snapshot,())
        assert series is not None and snapshot is not None
        manifest=json.loads(snapshot['manifest_json'])
        if not isinstance(manifest,dict):
            return self._result(claim,ResolutionStatus.INCOMPLETE,'metadata_manifest_invalid',snapshot,())
        members={r['tmdb_id'] for r in self.conn.execute('SELECT tmdb_id FROM episode_external_series WHERE series_id=?',(claim.series_id,))}
        fetched=datetime.fromisoformat(snapshot['fetched_at'])
        fresh=fetched.tzinfo is not None and timedelta(0)<=now-fetched<=MAX_METADATA_AGE
        if manifest.get('schema') == 2:
            from .provider_resolution import resolve_variants
            status,reason,provider_matches=resolve_variants(self.conn,claim,snapshot,manifest,
                                                  primary=series['primary_tmdb_id'],members=members,fresh=fresh)
            return self._result(claim,status,reason,snapshot,provider_matches)
        if claim.variant_id is not None:
            return self._result(claim,ResolutionStatus.INCOMPLETE,'index_variant_not_ready',snapshot,())
        counts:dict[int,dict[str,int]]={}
        for r in self.conn.execute("""SELECT a.tmdb_id,a.season,count(*) count FROM episode_external_alias a
            JOIN episode_external_series s ON s.tmdb_id=a.tmdb_id
            WHERE s.series_id=? AND a.state='active' AND a.season>0 GROUP BY a.tmdb_id,a.season""",(claim.series_id,)):
            counts.setdefault(r['tmdb_id'],{})[str(r['season'])]=r['count']
        complete=coverage_complete(manifest,members)
        count_matches=complete and all(counts.get(s['tmdbId'],{})==s['receivedEpisodeCounts'] for s in manifest['sources'])
        requires_unique=claim.mode=='auto' 
        if requires_unique and (not fresh or not count_matches or not complete
                                or manifest.get('continuousComplete') is not True
                                or manifest.get('seasonalComplete') is not True):
            return self._result(claim,ResolutionStatus.INCOMPLETE,'metadata_incomplete_or_stale',snapshot,())
        entries=self.conn.execute('SELECT * FROM episode_index_entry WHERE snapshot_id=?',(snapshot['id'],)).fetchall()
        known_seasons={e['season'] for e in entries if e['scheme']=='seasonal' and e['season']>0}
        native=self.conn.execute("""SELECT a.* FROM episode_external_alias a JOIN episode_identity e ON e.id=a.episode_id
            WHERE e.series_id=? AND a.state='active'""",(claim.series_id,)).fetchall()
        outputs:dict[str,list[NativeCoordinate]]={}
        for row in native:
            if row['tmdb_id']==series['primary_tmdb_id']:
                outputs.setdefault(row['episode_id'],[]).append(NativeCoordinate(row['tmdb_id'],row['season'],row['episode']))
        if claim.mode=='native':
            namespace=claim.source_tmdb_id or series['primary_tmdb_id']
            native=[r for r in native if r['tmdb_id']==namespace]
        by_number:dict[int,set[str]]={}
        if claim.mode in ('auto','native'):
            for row in native:
                if row['season']==claim.season if claim.season is not None else row['season']>0:
                    by_number.setdefault(row['episode'],set()).add(row['episode_id'])
        for entry in entries:
            if claim.mode not in ('auto',entry['scheme']):
                continue
            if claim.season==0:applies=entry['season']==0
            elif entry['season']==0:applies=False
            elif entry['scheme']=='continuous':
                applies=(claim.mode=='continuous' or claim.season is None or claim.season==1 or claim.season in known_seasons)
            else:applies=claim.season is None or entry['season']==claim.season
            if applies:
                by_number.setdefault(entry['episode'],set()).add(entry['episode_id'])
        matches=[]
        for number in claim.episodes:
            targets=by_number.get(number,set())
            candidates=outputs.get(next(iter(targets)),[]) if len(targets)==1 else []
            output=candidates[0] if len(candidates)==1 else None
            matches.append(EpisodeMatch(number,tuple(sorted(targets)),output))
        if any(len(m.episode_ids)>1 for m in matches):
            status=ResolutionStatus.AMBIGUOUS;reason='multiple_episode_identities'
        elif any(not m.episode_ids for m in matches):
            status=ResolutionStatus.CONFLICT;reason='episode_not_indexed'
        elif any(m.output is None for m in matches):
            status=ResolutionStatus.CONFLICT;reason='native_output_coordinate_missing'
        return self._result(claim,status,reason,snapshot,tuple(matches))

    @staticmethod
    def _result(claim: SourceClaim, status: ResolutionStatus, reason: str,
                snapshot: sqlite3.Row | None, matches: tuple[EpisodeMatch,...]) -> Resolution:
        # Revision/fetch time are deliberately absent: unrelated growth can
        # renew a proof, but changed candidate identities or output cannot.
        dependency=resolution_dependency(claim,status,reason,matches)
        return Resolution(claim,status,reason,snapshot['id'] if snapshot else None,
                          snapshot['revision'] if snapshot else 0,matches,dependency)

    def validate(self, proof: Resolution, *, now: datetime | None = None) -> bool:
        current=self.resolve(proof.claim,now=now)
        return (proof.status==current.status==ResolutionStatus.RESOLVED
                and proof.dependency_sha256==current.dependency_sha256)

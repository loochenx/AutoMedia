"""Read-only deterministic numbering; no dates guessed and no provider access."""
from __future__ import annotations

from datetime import datetime, timedelta
from dataclasses import asdict, replace
import json
import sqlite3

from app.contracts.episode_identity import episode_now
from app.contracts.episode_identity import (
    CoordinateQuery, CoordinateResolution, EpisodeIdentityError, EpisodeMatch, Resolution, ResolutionStatus, SourceClaim, NativeCoordinate, digest, resolution_dependency, coordinate_leaf,
)
from app.services.episode_evidence import origin_fingerprint
from app.services.resource_parsing import PARSER_VERSION
from app.contracts.episode_metadata import MAX_METADATA_AGE
from .season_guard import CROSS_SEASON, season_collision
from .store import EpisodeIdentityStore, coverage_complete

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
            if expires.tzinfo is None or expires<=episode_now():
                return None
        except (ValueError,TypeError):
            return None
    return digest([origin_fingerprint(value),value['resource_id'],value['share_url'],
                   value.get('transfer_type'),value.get('stale_at'),value.get('structured_kind'),value.get('coverage_kind')])


class EpisodeResolver:
    def __init__(self, conn: sqlite3.Connection):
        self.conn=conn
        self.store=EpisodeIdentityStore(conn)

    def resolve_many(self,claims: list[SourceClaim]) -> list[Resolution]:
        """Batch single-coordinate statements without per-origin SQL reads."""
        from .source_store import EpisodeSourceStore
        if len(claims)>1000 or any(len(c.episodes)!=1 or c.declaration_id is None for c in claims):
            raise EpisodeIdentityError('source_batch_invalid')
        from .numbering_review import PREFIX
        reviewed = {claim for claim in claims if (claim.variant_id or '').startswith(PREFIX)}
        current=EpisodeSourceStore(self.conn).validate_many(claims)
        grouped: dict[tuple,list[SourceClaim]]={}
        for claim in claims:
            if claim in reviewed:
                continue
            key=(claim.series_id,claim.season,claim.mode,claim.variant_id,claim.source_tmdb_id)
            grouped.setdefault(key,[]).append(claim)
        coordinates={};snapshots={}
        for key,group in grouped.items():
            representative=group[0]
            query=CoordinateQuery(representative.series_id,tuple(sorted({c.episodes[0] for c in group})),
                representative.season,representative.mode,source_tmdb_id=representative.source_tmdb_id,variant_id=representative.variant_id)
            coordinates[key]=self.resolve_coordinates(query)
            snapshots[key]=self._active_rows(representative.series_id)[1]
        conflicts: dict[str,set[str]]={}
        origins=list({c.origin_id for c in claims})
        for offset in range(0,len(origins),400):
            ids=origins[offset:offset+400];marks=','.join('?' for _ in ids)
            for row in self.conn.execute(f'''SELECT o.id,c.episode_id FROM resource_origin o
                JOIN episode_acquisition_conflict c ON c.resource_id=o.resource_id
                WHERE o.id IN({marks}) AND c.state='open' ''',ids):
                conflicts.setdefault(row['id'],set()).add(row['episode_id'])
        result=[]
        for claim in claims:
            if claim in reviewed:
                result.append(self.resolve(claim))
                continue
            key=(claim.series_id,claim.season,claim.mode,claim.variant_id,claim.source_tmdb_id)
            numeric=coordinates[key];snapshot=snapshots[key]
            if claim.excluded or not current[claim]:
                result.append(self._result(claim,ResolutionStatus.EXCLUDED if claim.excluded else ResolutionStatus.CONFLICT,
                    'source_excluded' if claim.excluded else 'source_changed',snapshot,(),conflicts=set()))
                continue
            leaf=coordinate_leaf(numeric,claim.episodes[0])
            result.append(self._result(claim,leaf.status,leaf.reason,snapshot,leaf.matches,conflicts=conflicts.get(claim.origin_id,set())))
        return result

    def _active_rows(self,series_id: str) -> tuple[sqlite3.Row | None,sqlite3.Row | None]:
        if not self.conn.in_transaction:
            raise RuntimeError('episode_identity_requires_read_snapshot')
        series=self.conn.execute('SELECT * FROM episode_series WHERE id=?',(series_id,)).fetchone()
        snapshot=self.conn.execute("SELECT * FROM episode_index_snapshot WHERE id=? AND series_id=? AND revision=? AND state='published'",
                                   (series['active_snapshot_id'],series_id,series['revision'])).fetchone() if series else None
        return series,snapshot

    def resolve_coordinates(self,query: CoordinateQuery, *, now: datetime | None = None, origin_id: str | None = None) -> CoordinateResolution:
        series,snapshot=self._active_rows(query.series_id)
        now=now or episode_now()
        if now.tzinfo is None:
            raise EpisodeIdentityError('resolution_time_naive')
        status,reason,matches=self._numbers(query,series,snapshot,now,origin_id=origin_id)
        dependency=digest([asdict(query),status.value,reason,[asdict(m) for m in matches]])
        return CoordinateResolution(query,status,reason,snapshot['id'] if snapshot else None,
                                    snapshot['revision'] if snapshot else 0,matches,dependency)

    def resolve(self, claim: SourceClaim, *, now: datetime | None = None) -> Resolution:
        if not self.conn.in_transaction:
            raise RuntimeError('episode_identity_requires_read_snapshot')
        now=now or episode_now()
        if now.tzinfo is None:
            raise EpisodeIdentityError('resolution_time_naive')
        series,snapshot=self._active_rows(claim.series_id)
        reason='resolved';status=ResolutionStatus.RESOLVED
        source_current=True
        if claim.declaration_id is not None:
            from .source_store import EpisodeSourceStore
            try:
                EpisodeSourceStore(self.conn).validate(claim)
            except EpisodeIdentityError:
                source_current=False
        else:
            source_current=source_fingerprint(self.conn,claim.origin_id)==claim.source_sha256
        if claim.excluded:
            status=ResolutionStatus.EXCLUDED;reason='source_excluded'
        elif not source_current:
            status=ResolutionStatus.CONFLICT;reason='source_changed'
        if status!=ResolutionStatus.RESOLVED:
            return self._result(claim,status,reason,snapshot,())
        status,reason,matches=self._numbers(claim,series,snapshot,now,origin_id=claim.origin_id)
        return self._result(claim,status,reason,snapshot,matches)

    def _numbers(self,claim: SourceClaim | CoordinateQuery,series: sqlite3.Row | None,snapshot: sqlite3.Row | None,
                 now: datetime, *, origin_id: str | None = None) -> tuple[ResolutionStatus,str,tuple[EpisodeMatch,...]]:
        result = self._raw_numbers(claim, series, snapshot, now, origin_id=origin_id)
        status, reason, matches = result
        if not snapshot or claim.mode != "auto" or not claim.season or claim.season <= 1:
            return result
        # A group can repeat S01E01 as S02E01. Deduplicating identities then
        # hides the ambiguity, even beyond the end of that group's segment.
        collisions: dict[tuple[int, int], bool] = {}
        guarded = []
        for match in matches:
            output = match.output
            if output and not match.reason and output.episode == match.declared_episode:
                key = (output.tmdb_id, output.season)
                if key not in collisions:
                    collisions[key] = season_collision(self.conn, snapshot["id"], claim.season, *key)
                if collisions[key]:
                    match = replace(match, reason=CROSS_SEASON, status=ResolutionStatus.AMBIGUOUS)
            guarded.append(match)
        if not any(collisions.values()):
            return result
        if status == ResolutionStatus.RESOLVED:
            status, reason = ResolutionStatus.AMBIGUOUS, CROSS_SEASON
        return status, reason, tuple(guarded)

    def _raw_numbers(self,claim: SourceClaim | CoordinateQuery,series: sqlite3.Row | None,snapshot: sqlite3.Row | None,
                 now: datetime, *, origin_id: str | None = None) -> tuple[ResolutionStatus,str,tuple[EpisodeMatch,...]]:
        status,reason=ResolutionStatus.RESOLVED,'resolved'
        if series is None or not series['primary_tmdb_id']:
            return ResolutionStatus.CONFLICT,'primary_tmdb_required',()
        if snapshot is None:
            return ResolutionStatus.INCOMPLETE,'index_not_ready',()
        if isinstance(claim, SourceClaim) and claim.variant_id:
            from .numbering_review import PREFIX, resolve_review
            if claim.variant_id.startswith(PREFIX):
                return resolve_review(self.conn,claim,series['primary_tmdb_id'],now)
        if claim.source_tmdb_id is not None:
            member=self.conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(claim.source_tmdb_id,)).fetchone()
            if not member or member['series_id']!=claim.series_id:
                return ResolutionStatus.CONFLICT,'native_namespace_not_confirmed',()
        manifest=json.loads(snapshot['manifest_json'])
        if not isinstance(manifest,dict):
            return ResolutionStatus.INCOMPLETE,'metadata_manifest_invalid',()
        members={r['tmdb_id'] for r in self.conn.execute('SELECT tmdb_id FROM episode_external_series WHERE series_id=?',(claim.series_id,))}
        fetched=datetime.fromisoformat(snapshot['fetched_at'])
        fresh=fetched.tzinfo is not None and timedelta(0)<=now-fetched<=MAX_METADATA_AGE
        if manifest.get('schema') == 2:
            from .provider_resolution import resolve_variants
            return resolve_variants(self.conn,claim,snapshot,manifest,
                                    primary=series['primary_tmdb_id'],members=members,now=now)
        if manifest.get("nativeOnly") is True:
            season = claim.season
            if season is None and claim.mode == "auto":
                schedule = self.conn.execute("SELECT * FROM tmdb_subscription_schedule WHERE tmdb_id=?",
                    (series["primary_tmdb_id"],)).fetchone()
                if schedule:
                    seasons = json.loads(schedule["season_counts_json"])
                    observed = datetime.fromisoformat(schedule["fetched_at"])
                    if (isinstance(seasons, dict) and set(seasons) == {"1"} and type(seasons["1"]) is int
                            and max(claim.episodes) <= seasons["1"] and observed.tzinfo
                            and timedelta(0) <= now - observed <= MAX_METADATA_AGE):
                        season = 1
            if len(members) != 1 or season is None or claim.mode not in ("auto", "native") or claim.variant_id is not None:
                return ResolutionStatus.INCOMPLETE, "native_coordinate_required", ()
            matches = []
            for number in claim.episodes:
                coordinate = NativeCoordinate(series["primary_tmdb_id"], season, number)
                if claim.mode == "auto":
                    origin = origin_id
                    mappings = self.conn.execute("""SELECT origin_id,source_sha256,episode_id,active FROM episode_index_source_coordinate
                        WHERE snapshot_id=? AND season=? AND episode=? AND (origin_id='' OR origin_id=? OR ? IS NULL)""",
                        (snapshot["id"],season,number,origin,origin)).fetchall()
                    if mappings:
                        targets = {r["episode_id"] for r in mappings}
                        scoped = [r for r in mappings if r["origin_id"]]
                        # A filename alone cannot inherit a different publisher's declaration.
                        verified = not scoped or (origin and all(r["source_sha256"] == source_fingerprint(self.conn,origin) for r in scoped))
                        target = next(iter(targets)) if verified and len(targets)==1 and all(r["active"] for r in mappings) else None
                        output = self.store.output(target) if target else None
                        matches.append(EpisodeMatch(number,(target,),output) if target and output else
                                       EpisodeMatch(number,(),None,"source_coordinates_ambiguous",ResolutionStatus.CONFLICT))
                        continue
                alias = self.conn.execute("""SELECT episode_id FROM episode_external_alias WHERE tmdb_id=?
                    AND season=? AND episode=? AND state='active'""", (coordinate.tmdb_id, coordinate.season, number)).fetchone()
                if alias is None or self.store.output(alias[0]) != coordinate:
                    matches.append(EpisodeMatch(number, (), None, "native_output_coordinate_missing", ResolutionStatus.CONFLICT))
                    continue
                matches.append(EpisodeMatch(number, (alias[0],), coordinate))
            if any(not item.episode_ids for item in matches):
                return ResolutionStatus.CONFLICT, "native_output_coordinate_missing", tuple(matches)
            return ResolutionStatus.RESOLVED, "resolved", tuple(matches)
        if not fresh:
            return ResolutionStatus.INCOMPLETE,'metadata_incomplete_or_stale',()
        if claim.variant_id is not None:
            return ResolutionStatus.INCOMPLETE,'index_variant_not_ready',()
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
            return ResolutionStatus.INCOMPLETE,'metadata_incomplete_or_stale',()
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
        return status,reason,tuple(matches)

    def _result(self, claim: SourceClaim, status: ResolutionStatus, reason: str,
                snapshot: sqlite3.Row | None, matches: tuple[EpisodeMatch,...], *, conflicts: set[str] | None=None) -> Resolution:
        # Revision/fetch time are deliberately absent: unrelated growth can
        # renew a proof, but changed candidate identities or output cannot.
        if claim.declaration_id is not None and matches:
            if conflicts is None:
                conflicts={r['episode_id'] for r in self.conn.execute('''SELECT c.episode_id FROM episode_acquisition_conflict c
                    JOIN resource_origin o ON o.resource_id=c.resource_id WHERE o.id=? AND c.state='open' ''',(claim.origin_id,))}
            if any(conflicts.intersection(m.episode_ids) for m in matches):
                matches=tuple(replace(m,reason='file_observation_conflict',status=ResolutionStatus.CONFLICT)
                              if conflicts.intersection(m.episode_ids) else m for m in matches)
                status,reason=ResolutionStatus.CONFLICT,'file_observation_conflict'
        dependency=resolution_dependency(claim,status,reason,matches)
        return Resolution(claim,status,reason,snapshot['id'] if snapshot else None,
                          snapshot['revision'] if snapshot else 0,matches,dependency)

    def validate(self, proof: Resolution, *, now: datetime | None = None) -> bool:
        current=self.resolve(proof.claim,now=now)
        return (proof.status==current.status==ResolutionStatus.RESOLVED
                and proof.dependency_sha256==current.dependency_sha256)

"""Caller-owned source interpretation transactions, independent of file facts."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
import json
import sqlite3
from typing import cast

from app.contracts.episode_identity import episode_now, publication_id
from app.contracts.episode_identity import EpisodeIdentityError, ExpectedEpisodeTarget, NumberingMode, SourceClaim, canonical_json, digest, utc_stamp
from app.contracts.resources import download_link_filename, normalize_title
from app.services.resource_parsing import claim_text, number_claim
from app.services.share_pick import names_work
from pathlib import PurePosixPath
from . import torrent_scope
from .declarations import CLAIM_PARSER_VERSION, MAX_DECLARATION_TEXT_BYTES, parse_declarations
from .store import EpisodeIdentityStore


def original_source(conn: sqlite3.Connection, origin_id: str) -> tuple[sqlite3.Row,str] | None:
    row = conn.execute('''SELECT o.*,i.share_url,i.permanent_state FROM resource_origin o
        JOIN resource_item i ON i.id=o.resource_id WHERE o.id=? AND o.enabled=1''',(origin_id,)).fetchone()
    if row is None:
        return None
    fingerprint=original_fingerprint(dict(row))
    return (row,fingerprint) if fingerprint is not None else None


def original_fingerprint(row: dict, *, now: datetime | None = None) -> str | None:
    if not row['enabled'] or row['permanent_state']:
        return None
    if row['stale_at']:
        try:
            expiry=datetime.fromisoformat(row['stale_at'].replace('Z','+00:00'))
            if expiry.tzinfo is None or expiry <= (now or episode_now()):
                return None
        except (ValueError,TypeError):
            return None
    pinned = torrent_scope.from_origin(row)
    if pinned is not None:
        return pinned.fingerprint(row['id'])
    filename=download_link_filename(row['share_url']) if row['transfer_type'] in ('magnet','ed2k') else None
    text=filename or '\n'.join(str(row[k] or '') for k in ('title','work_title'))
    fingerprint=digest([CLAIM_PARSER_VERSION,row['id'],row['resource_id'],row['share_url'],
                        row['transfer_type'],claim_text(text)])
    return fingerprint


def binding_titles_many(conn: sqlite3.Connection,resource_ids: list[str]) -> dict[str,dict[str,list[str]]]:
    result: dict[str,dict[str,list[str]]]={}
    for offset in range(0,len(resource_ids),400):
        ids=resource_ids[offset:offset+400];marks=','.join('?' for _ in ids)
        rows=conn.execute(f'''SELECT b.resource_id,m.title,m.original_title,es.series_id FROM resource_media_binding b
            JOIN catalog_media m ON m.id=b.media_id JOIN episode_external_series es ON es.tmdb_id=m.tmdb_id
            WHERE b.resource_id IN({marks}) AND m.media_kind='tv' AND b.match_state IN('auto','confirmed')''',ids).fetchall()
        for row in rows:
            result.setdefault(row['resource_id'],{}).setdefault(row['series_id'],[]).extend(
                str(row[k]) for k in ('title','original_title') if row[k])
    series=list({series for works in result.values() for series in works})
    names: dict[str,list[str]]={}
    for offset in range(0,len(series),400):
        ids=series[offset:offset+400];marks=','.join('?' for _ in ids)
        for row in conn.execute(f'''SELECT e.series_id,s.title,s.original_title,s.aliases,s.tmdb_english_title FROM subscription s
            JOIN episode_external_series e ON e.tmdb_id=s.tmdb_id WHERE s.kind='tv' AND e.series_id IN({marks})''',ids):
            target=names.setdefault(row['series_id'],[])
            from app.domain import subscription_titles
            target.extend(subscription_titles(dict(row)))
    for works in result.values():
        for series_id,values in works.items():values.extend(names.get(series_id,[]))
    return result


def binding_titles(conn: sqlite3.Connection,resource_id: str) -> dict[str,list[str]]:
    # A confirmed member can be called "第二季" in the old subscription while
    # its original source names the work without that suffix. Only already
    # associated members contribute names; this never merges works by title.
    return binding_titles_many(conn,[resource_id]).get(resource_id,{})


class EpisodeSourceStore:
    def __init__(self,conn: sqlite3.Connection):
        self.conn=conn

    def validate_many(self,claims: list[SourceClaim]) -> dict[SourceClaim,bool]:
        """Validate a bounded set with batch reads, retaining each work scope."""
        if not self.conn.in_transaction:
            raise RuntimeError('source_statement_requires_read_snapshot')
        if len(claims)>1000 or any(c.declaration_id is None for c in claims):
            raise EpisodeIdentityError('source_batch_invalid')
        statements: dict[str,sqlite3.Row]={};origins: dict[str,dict]={}
        identifiers=list({c.declaration_id for c in claims if c.declaration_id is not None})
        for offset in range(0,len(identifiers),400):
            ids=identifiers[offset:offset+400];marks=','.join('?' for _ in ids)
            statements.update((r['id'],r) for r in self.conn.execute(f'''SELECT s.* FROM episode_source_statement s
                JOIN episode_source_statement_head h ON h.statement_id=s.id AND h.active=1 WHERE s.id IN({marks})''',ids))
        origin_ids=list({c.origin_id for c in claims})
        for offset in range(0,len(origin_ids),400):
            ids=origin_ids[offset:offset+400];marks=','.join('?' for _ in ids)
            origins.update((r['id'],dict(r)) for r in self.conn.execute(f'''SELECT o.*,i.share_url,i.permanent_state
                FROM resource_origin o JOIN resource_item i ON i.id=o.resource_id WHERE o.id IN({marks})''',ids))
        titles=binding_titles_many(self.conn,list({r['resource_id'] for r in origins.values()}))
        now=episode_now()
        fingerprints={key:original_fingerprint(row,now=now) for key,row in origins.items()}
        result={}
        for claim in claims:
            assert claim.declaration_id is not None
            row=statements.get(claim.declaration_id);origin=origins.get(claim.origin_id)
            valid=(row is not None and origin is not None and fingerprints.get(claim.origin_id)==claim.source_sha256
                and row['source_sha256']==claim.source_sha256 and row['series_id']==claim.series_id
                and row['origin_id']==claim.origin_id and row['claim_season']==(claim.season if claim.season is not None else -1)
                and bool(row['excluded'])==claim.excluded and set(claim.episodes)<=set(json.loads(row['episodes_json'])))
            if valid:
                assert row is not None and origin is not None
                owners={series for series,names in titles.get(origin['resource_id'],{}).items() if names_work(row['title'],names)}
                valid=owners=={claim.series_id}
            result[claim]=bool(valid)
        return result

    def prepare(self, origin_id: str, series_id: str) -> list[str]:
        """Bind individual original work declarations to an already bound work."""
        store=EpisodeIdentityStore(self.conn)
        with store.write():
            source=original_source(self.conn,origin_id)
            if source is None:
                raise EpisodeIdentityError('source_not_available')
            origin,sha=source
            titles=binding_titles(self.conn,origin['resource_id'])
            if series_id not in titles:
                raise EpisodeIdentityError('identity_work_binding_required')
            filename=download_link_filename(origin['share_url']) if origin['transfer_type'] in ('magnet','ed2k') else None
            pinned = torrent_scope.from_origin(dict(origin))
            if pinned is not None:
                filename = PurePosixPath(pinned.evidence.main_path).name
            declarations=parse_declarations(filename or '\n'.join(str(origin[k] or '') for k in ('title','work_title')),file_name=bool(filename))
            original=canonical_json({'title':origin['title'],'workTitle':origin['work_title'],
                                     'downloadFilename':filename,'transferType':origin['transfer_type'],
                                     **({'torrentScope':pinned.serialized()} if pinned else {})})
            if len(original.encode())>MAX_DECLARATION_TEXT_BYTES:
                raise EpisodeIdentityError('source_declaration_oversized')
            previous=self.conn.execute('SELECT * FROM episode_source_statement_head WHERE origin_id=? AND series_id=?',
                                       (origin_id,series_id)).fetchall()
            retained=set();identifiers=[];now=utc_stamp()
            for declaration in declarations:
                work_title=declaration.title
                bare=number_claim(work_title)
                if bare and declaration.season is None and declaration.episodes==(bare[1],):
                    owners={series for series,names in titles.items() if any(normalize_title(bare[0])==normalize_title(name) for name in names)}
                    work_title=bare[0]
                else:
                    owners={series for series,names in titles.items() if names_work(work_title,names)}
                if owners != {series_id}:
                    continue
                season=declaration.season if declaration.season is not None else -1
                prior=self.conn.execute('''SELECT id FROM episode_source_statement WHERE origin_id=? AND series_id=?
                    AND work_scope=? AND claim_season=? AND source_sha256=?''',
                    (origin_id,series_id,declaration.work_scope,season,sha)).fetchone()
                identifier=prior['id'] if prior else publication_id('source', (origin_id,series_id,declaration.work_scope,season,sha))
                if prior is None:
                    self.conn.execute('INSERT INTO episode_source_statement VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (identifier,origin_id,series_id,declaration.work_scope,work_title,season,
                         canonical_json(declaration.episodes),int(declaration.excluded),sha,CLAIM_PARSER_VERSION,original,now))
                self.conn.execute('''INSERT INTO episode_source_statement_head VALUES(?,?,?,?,?,1,1,?)
                    ON CONFLICT(origin_id,series_id,work_scope,claim_season) DO UPDATE SET
                    statement_id=excluded.statement_id,active=1,revision=episode_source_statement_head.revision+1,updated_at=excluded.updated_at
                    WHERE episode_source_statement_head.statement_id!=excluded.statement_id OR episode_source_statement_head.active=0''',
                    (origin_id,series_id,declaration.work_scope,season,identifier,now))
                identifiers.append(identifier);retained.add((declaration.work_scope,season))
            for head in previous:
                if head['active'] and (head['work_scope'],head['claim_season']) not in retained:
                    self.conn.execute('''UPDATE episode_source_statement_head SET active=0,revision=revision+1,updated_at=?
                        WHERE origin_id=? AND series_id=? AND work_scope=? AND claim_season=?''',
                        (now,origin_id,series_id,head['work_scope'],head['claim_season']))
            return identifiers

    def _base_claim(self, statement_id: str, *, episodes: tuple[int,...] | None = None) -> SourceClaim:
        if not self.conn.in_transaction:
            raise RuntimeError('source_statement_requires_read_snapshot')
        row=self.conn.execute('''SELECT s.* FROM episode_source_statement s
            JOIN episode_source_statement_head h ON h.statement_id=s.id AND h.active=1
            WHERE s.id=?''',(statement_id,)).fetchone()
        if row is None:
            raise EpisodeIdentityError('source_statement_withdrawn')
        claim=SourceClaim(row['series_id'],row['origin_id'],row['source_sha256'],
            tuple(json.loads(row['episodes_json'])) if episodes is None else episodes,
            row['claim_season'] if row['claim_season']>=0 else None,'auto',bool(row['excluded']),
            declaration_id=statement_id)
        self.validate(claim)
        return claim

    def claims(self, statement_id: str, *, episodes: tuple[int,...] | None = None) -> list[SourceClaim]:
        base=self._base_claim(statement_id,episodes=episodes)
        choices={row['claim_episode']:row for row in self.conn.execute('SELECT * FROM episode_statement_choice WHERE statement_id=?',(statement_id,))}
        groups: dict[tuple,list[int]]={}
        for number in base.episodes:
            choice=choices.get(number)
            selection=(choice['mode'],choice['variant_id'],choice['source_tmdb_id']) if choice else ('auto',None,None)
            if not choice and len(base.episodes) == 1:
                from .numbering_review import confirmation_variant
                variant = confirmation_variant(self.conn, base)
                if variant:
                    selection = ('seasonal',variant,None)
            groups.setdefault(selection,[]).append(number)
        return [replace(base,episodes=tuple(numbers),mode=selection[0],variant_id=selection[1],source_tmdb_id=selection[2])
                for selection,numbers in groups.items()]

    def claim(self, statement_id: str, *, episodes: tuple[int,...] | None = None) -> SourceClaim:
        groups=self.claims(statement_id)
        requested=set(episodes) if episodes is not None else {n for c in groups for n in c.episodes}
        selected=[replace(c,episodes=tuple(n for n in c.episodes if n in requested)) for c in groups if set(c.episodes)&requested]
        if len(selected)!=1 or set(selected[0].episodes)!=requested:
            raise EpisodeIdentityError('source_interpretation_partition_required')
        return selected[0]

    def frozen_statement(self,claim: SourceClaim) -> sqlite3.Row:
        if not self.conn.in_transaction:
            raise RuntimeError('source_statement_requires_read_snapshot')
        row=self.conn.execute('''SELECT s.*,o.source_key AS origin_source_key,o.provider AS origin_provider
            FROM episode_source_statement s JOIN resource_origin o ON o.id=s.origin_id
            WHERE s.id=?''',(claim.declaration_id,)).fetchone()
        if (row is None or row['source_sha256']!=claim.source_sha256
                or row['series_id']!=claim.series_id or row['origin_id']!=claim.origin_id
                or row['claim_season']!=(claim.season if claim.season is not None else -1)
                or bool(row['excluded'])!=claim.excluded or not set(claim.episodes)<=set(json.loads(row['episodes_json']))):
            raise EpisodeIdentityError('identity_source_claim_changed')
        return row

    def confirmed_coordinates(self,claim: SourceClaim) -> set[int]:
        """A withdrawn interpretation must not keep disambiguating new writes."""
        statement = self.frozen_statement(claim)
        numbers = set(claim.episodes)
        # The submit permit records a single leaf. Only a fully confirmed
        # continuous pack may disambiguate a sibling from that same statement.
        if claim.mode == "continuous" and claim.season is None:
            from .confirmed_pack import whole_pack
            try:
                if whole_pack(self.conn, claim):
                    numbers = set(json.loads(statement["episodes_json"]))
            except EpisodeIdentityError:
                pass
        return {row['claim_episode'] for row in self.conn.execute(
            'SELECT * FROM episode_statement_choice WHERE statement_id=?',(claim.declaration_id,))
            if row['claim_episode'] in numbers
            and (row['mode'],row['variant_id'],row['source_tmdb_id'])==(claim.mode,claim.variant_id,claim.source_tmdb_id)}

    def validate(self,claim: SourceClaim) -> None:
        row=self.frozen_statement(claim)
        source=original_source(self.conn,claim.origin_id)
        active=self.conn.execute('SELECT 1 FROM episode_source_statement_head WHERE statement_id=? AND active=1',(claim.declaration_id,)).fetchone()
        if source is None or source[1]!=claim.source_sha256 or not active:
            raise EpisodeIdentityError('identity_source_claim_changed')
        titles=binding_titles(self.conn,source[0]['resource_id'])
        owners={series for series,names in titles.items() if names_work(row['title'],names)}
        if owners!={claim.series_id}:
            raise EpisodeIdentityError('identity_work_binding_required')

    def confirm(self,statement_id: str, *, expected_revision: int, mode: str,
                variant_id: str | None = None, source_tmdb_id: int | None = None,
                episodes: tuple[int,...] | None = None,expected_targets: tuple[ExpectedEpisodeTarget,...] | None = None) -> dict:
        from .resolver import EpisodeResolver
        with EpisodeIdentityStore(self.conn).write():
            claim=self._base_claim(statement_id,episodes=episodes)
            head=self.conn.execute('SELECT revision FROM episode_source_statement_head WHERE statement_id=? AND active=1',(statement_id,)).fetchone()
            if type(expected_revision) is not int or head is None or head['revision']!=expected_revision:
                raise EpisodeIdentityError('source_statement_revision_conflict')
            if mode not in ('auto','native','continuous','seasonal'):
                raise EpisodeIdentityError('source_numbering_mode_invalid')
            proposed=replace(claim,mode=cast(NumberingMode,mode),variant_id=variant_id,source_tmdb_id=source_tmdb_id)
            proof=EpisodeResolver(self.conn).resolve(proposed)
            if mode!='auto' and proof.status!='resolved':
                raise EpisodeIdentityError('source_interpretation_not_resolved')
            if expected_targets is not None and mode!='auto':
                actual={(m.declared_episode,m.episode_ids[0],m.output) for m in proof.matches if len(m.episode_ids)==1 and m.output is not None}
                expected={(t.declared_episode,t.episode_id,t.output) for t in expected_targets}
                if actual!=expected or len(expected)!=len(proposed.episodes):
                    raise EpisodeIdentityError('source_interpretation_target_changed')
            self.conn.executemany('''INSERT INTO episode_statement_choice VALUES(?,?,?,?,?,?) ON CONFLICT(statement_id,claim_episode)
                DO UPDATE SET mode=excluded.mode,variant_id=excluded.variant_id,source_tmdb_id=excluded.source_tmdb_id,updated_at=excluded.updated_at''',
                [(statement_id,number,mode,variant_id,source_tmdb_id,utc_stamp()) for number in proposed.episodes])
            self.conn.execute('UPDATE episode_source_statement_head SET revision=revision+1,updated_at=? WHERE statement_id=?',
                              (utc_stamp(),statement_id))
            if proof.snapshot_id is not None:
                EpisodeIdentityStore(self.conn).record_resolution(proof,confirmed_by='user')
                from .source_wakeup import wake_source_targets
                wake_source_targets(self.conn, claim.series_id, proof.targets, checkpoint=lambda: None)
            EpisodeIdentityStore(self.conn).record_event(claim.series_id,'source_interpretation_confirmed',
                {'statementId':statement_id,'revision':expected_revision+1,'selection':{k:v for k,v in asdict(proposed).items() if k in ('mode','variant_id','source_tmdb_id')}})
            return {'statementId':statement_id,'revision':expected_revision+1,'status':proof.status.value}

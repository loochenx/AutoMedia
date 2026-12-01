"""Bounded source backfill, with a durable generation and keyset watermark."""
from collections.abc import Callable
from dataclasses import dataclass
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, utc_stamp
from .resolver import EpisodeResolver
from .source_store import EpisodeSourceStore
from .store import EpisodeIdentityStore

SOURCE_PAGE_SIZE = 100


@dataclass(frozen=True)
class SourceProjectionPage:
    processed: int
    statements: int
    issues: int
    remaining: bool


def project_source_page(conn: sqlite3.Connection,series_id: str, *, checkpoint: Callable[[],None]) -> SourceProjectionPage:
    store=EpisodeIdentityStore(conn)
    with store.write():
        series=conn.execute('SELECT revision,active_snapshot_id FROM episode_series WHERE id=?',(series_id,)).fetchone()
        if series is None or series['active_snapshot_id'] is None:
            raise EpisodeIdentityError('index_not_ready')
        state=conn.execute('SELECT * FROM episode_source_projection WHERE series_id=?',(series_id,)).fetchone()
        now=utc_stamp()
        if state is None or state['completed_at'] or state['index_revision']!=series['revision']:
            since=state['completed_at'] if state and state['index_revision']==series['revision'] else None
            conn.execute('''INSERT INTO episode_source_projection VALUES(?,?,NULL,?,?,NULL,?)
                ON CONFLICT(series_id) DO UPDATE SET index_revision=excluded.index_revision,after_origin_id=NULL,
                started_at=excluded.started_at,since_at=excluded.since_at,completed_at=NULL,updated_at=excluded.updated_at''',
                (series_id,series['revision'],now,since,now))
            state=conn.execute('SELECT * FROM episode_source_projection WHERE series_id=?',(series_id,)).fetchone()
        assert state is not None
        origins=conn.execute('''SELECT o.id FROM resource_origin o WHERE o.id>? AND o.first_seen_at<=?
            AND (? IS NULL OR o.last_seen_at>?) AND (EXISTS(
              SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
              JOIN episode_external_series e ON e.tmdb_id=m.tmdb_id
              WHERE b.resource_id=o.resource_id AND e.series_id=? AND m.media_kind='tv' AND b.match_state IN('auto','confirmed'))
              OR EXISTS(SELECT 1 FROM episode_source_statement_head h WHERE h.origin_id=o.id AND h.series_id=? AND h.active=1))
            ORDER BY o.id LIMIT ?''',
            (state['after_origin_id'] or '',state['started_at'],state['since_at'],state['since_at'],series_id,series_id,SOURCE_PAGE_SIZE+1)).fetchall()
        statements=issues=0
        sources=EpisodeSourceStore(conn)
        for row in origins[:SOURCE_PAGE_SIZE]:
            checkpoint()
            try:
                identifiers=sources.prepare(row['id'],series_id)
                for identifier in identifiers:
                    checkpoint()
                    for claim in sources.claims(identifier):
                        proof=EpisodeResolver(conn).resolve(claim)
                        if proof.snapshot_id is not None:
                            store.record_resolution(proof,confirmed_by='user' if claim.mode!='auto' else 'resolver')
                    statements+=1
                conn.execute('DELETE FROM episode_source_projection_issue WHERE origin_id=? AND series_id=?',(row['id'],series_id))
            except EpisodeIdentityError as exc:
                code=str(exc)
                if code not in ('source_not_available','identity_work_binding_required','source_declaration_oversized',
                                'source_declaration_limit','source_interpretation_partition_required','identity_source_claim_changed'):
                    raise
                conn.execute('''INSERT INTO episode_source_projection_issue VALUES(?,?,?,?) ON CONFLICT(origin_id,series_id)
                    DO UPDATE SET error_code=excluded.error_code,updated_at=excluded.updated_at''',(row['id'],series_id,code,now))
                conn.execute('''UPDATE episode_source_statement_head SET active=0,revision=revision+1,updated_at=?
                    WHERE origin_id=? AND series_id=? AND active=1''',(now,row['id'],series_id))
                issues+=1
        remaining=len(origins)>SOURCE_PAGE_SIZE
        after=origins[SOURCE_PAGE_SIZE-1]['id'] if remaining else None
        conn.execute('UPDATE episode_source_projection SET after_origin_id=?,completed_at=?,updated_at=? WHERE series_id=?',
                     (after,None if remaining else state['started_at'],utc_stamp(),series_id))
        return SourceProjectionPage(min(len(origins),SOURCE_PAGE_SIZE),statements,issues,remaining)

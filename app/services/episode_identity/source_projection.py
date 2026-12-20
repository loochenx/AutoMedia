"""Bounded source backfill, with a durable generation and keyset watermark."""
from collections.abc import Callable
from dataclasses import dataclass
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, utc_stamp
from app.repositories import write_transaction
from .resolver import EpisodeResolver
from .source_store import EpisodeSourceStore
from .source_wakeup import wake_source_targets
from .store import EpisodeIdentityStore

SOURCE_PAGE_SIZE = 100


@dataclass(frozen=True)
class SourceProjectionPage:
    processed: int
    statements: int
    issues: int
    remaining: bool
    woken: int
    missing: int = 0
    unavailable: int = 0


def due_origins_sql(series: str, since: str) -> str:
    """The scheduler and the keyset reader must agree on the same changes."""
    # Older projections could advance past a new binding for an old origin.
    # Origins with no interpretable declarations get a durable issue below,
    # so the one-time repair does not continuously requeue them.
    return f"""
        SELECT o.id, o.first_seen_at
        FROM episode_external_series e JOIN catalog_media m ON m.tmdb_id=e.tmdb_id
        JOIN resource_media_binding b ON b.media_id=m.id
        JOIN resource_origin o ON o.resource_id=b.resource_id
        WHERE e.series_id={series} AND m.media_kind='tv' AND b.match_state IN ('auto','confirmed')
          AND ({since} IS NULL OR o.last_seen_at>{since} OR b.updated_at>{since}
               OR (NOT EXISTS (SELECT 1 FROM episode_source_statement_head h
                               WHERE h.origin_id=o.id AND h.series_id=e.series_id AND h.active=1)
                   AND NOT EXISTS (SELECT 1 FROM episode_source_projection_issue i
                                   WHERE i.origin_id=o.id AND i.series_id=e.series_id)))
        UNION ALL
        SELECT o.id, o.first_seen_at
        FROM episode_source_statement_head h JOIN resource_origin o ON o.id=h.origin_id
        WHERE h.series_id={series} AND h.active=1 AND NOT EXISTS (
            SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
            JOIN episode_external_series e ON e.tmdb_id=m.tmdb_id
            WHERE b.resource_id=o.resource_id AND e.series_id=h.series_id AND m.media_kind='tv'
              AND b.match_state IN ('auto','confirmed'))
    """


def project_waiting_series(conn: sqlite3.Connection, tmdb_id: int) -> int:
    """Project one newly collected page immediately. The scheduled job resumes larger sets."""
    with write_transaction(conn):
        series = conn.execute("""SELECT s.id FROM episode_external_series e
            JOIN episode_series s ON s.id=e.series_id
            WHERE e.tmdb_id=? AND s.active_snapshot_id IS NOT NULL""", (tmdb_id,)).fetchone()
        if not series:
            return 0
        return project_source_page(conn, series["id"], checkpoint=lambda: None).woken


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
        origins=conn.execute(f"""SELECT DISTINCT id FROM ({due_origins_sql(':series', ':since')})
            WHERE id>:after AND first_seen_at<=:started ORDER BY id LIMIT :page_limit""",
            {"series": series_id, "since": state["since_at"], "after": state["after_origin_id"] or "",
             "started": state["started_at"], "page_limit": SOURCE_PAGE_SIZE + 1}).fetchall()
        statements=issues=missing=unavailable=0
        targets: set[str] = set()
        sources=EpisodeSourceStore(conn)
        for row in origins[:SOURCE_PAGE_SIZE]:
            checkpoint()
            try:
                identifiers=sources.prepare(row['id'],series_id)
                if not identifiers:
                    raise EpisodeIdentityError('source_declaration_missing')
                for identifier in identifiers:
                    checkpoint()
                    for claim in sources.claims(identifier):
                        proof=EpisodeResolver(conn).resolve(claim)
                        if proof.snapshot_id is not None:
                            store.record_resolution(proof,confirmed_by='user' if claim.mode!='auto' else 'resolver')
                            targets.update(proof.targets)
                    statements+=1
                conn.execute('DELETE FROM episode_source_projection_issue WHERE origin_id=? AND series_id=?',(row['id'],series_id))
            except EpisodeIdentityError as exc:
                code=str(exc)
                if code not in ('source_not_available','identity_work_binding_required','source_declaration_oversized','source_declaration_missing',
                                'source_declaration_limit','source_interpretation_partition_required','identity_source_claim_changed'):
                    raise
                conn.execute('''INSERT INTO episode_source_projection_issue VALUES(?,?,?,?) ON CONFLICT(origin_id,series_id)
                    DO UPDATE SET error_code=excluded.error_code,updated_at=excluded.updated_at''',(row['id'],series_id,code,now))
                conn.execute('''UPDATE episode_source_statement_head SET active=0,revision=revision+1,updated_at=?
                    WHERE origin_id=? AND series_id=? AND active=1''',(now,row['id'],series_id))
                issues+=1
                missing += int(code == 'source_declaration_missing')
                unavailable += int(code == 'source_not_available')
        remaining=len(origins)>SOURCE_PAGE_SIZE
        after=origins[SOURCE_PAGE_SIZE-1]['id'] if remaining else None
        conn.execute('UPDATE episode_source_projection SET after_origin_id=?,completed_at=?,updated_at=? WHERE series_id=?',
                     (after,None if remaining else state['started_at'],utc_stamp(),series_id))
        woken = wake_source_targets(
            conn, series_id, targets, checkpoint=checkpoint, refresh_numbering=True,
        ) if origins else 0
        return SourceProjectionPage(min(len(origins),SOURCE_PAGE_SIZE),statements,issues,remaining,woken,missing,unavailable)

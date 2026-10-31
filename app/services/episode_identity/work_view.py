"""Read one work without loading raw provider snapshots or calling providers."""
from datetime import datetime,timezone
import sqlite3

from app.contracts.episode_associations import AssociatedTMDB,AssociationSummary,EpisodeWorkView
from .resolver import MAX_METADATA_AGE
from .store import EpisodeIdentityStore


def work_view(conn: sqlite3.Connection,tmdb_id: int, *, commands_enabled: bool,execution_supported: bool) -> EpisodeWorkView:
    if not conn.in_transaction:raise RuntimeError('identity_work_requires_snapshot')
    series=conn.execute('''SELECT s.*,x.state execution_state FROM episode_external_series e JOIN episode_series s ON s.id=e.series_id
        LEFT JOIN episode_execution_scope x ON x.series_id=s.id WHERE e.tmdb_id=?''',(tmdb_id,)).fetchone()
    if series is None:raise KeyError(tmdb_id)
    rows=conn.execute('''SELECT e.tmdb_id,p.complete,p.fetched_at,
        COALESCE((SELECT m.title FROM catalog_media m WHERE m.media_kind='tv' AND m.tmdb_id=e.tmdb_id LIMIT 1),
          (SELECT sub.title FROM subscription sub WHERE sub.kind='tv' AND sub.tmdb_id=e.tmdb_id ORDER BY sub.id LIMIT 1)) title,
        (SELECT count(*) FROM episode_provider_episode f WHERE f.snapshot_id=h.snapshot_id AND f.tmdb_id=e.tmdb_id) native_count,
        (SELECT count(*) FROM episode_external_alias a WHERE a.tmdb_id=e.tmdb_id AND a.state='active' AND (
          SELECT count(*) FROM episode_external_alias target WHERE target.episode_id=a.episode_id AND target.tmdb_id=? AND target.state='active')=1) mapped_count
        FROM episode_external_series e LEFT JOIN episode_provider_head h ON h.tmdb_id=e.tmdb_id
        LEFT JOIN episode_provider_snapshot p ON p.id=h.snapshot_id WHERE e.series_id=? ORDER BY e.tmdb_id LIMIT 100''',
        (series['primary_tmdb_id'],series['id'])).fetchall()
    links=conn.execute('''SELECT id,primary_tmdb_id,secondary_tmdb_id,revision,state FROM episode_series_association
        WHERE primary_series_id=? OR secondary_series_id=? ORDER BY updated_at DESC,id DESC LIMIT 101''',(series['id'],series['id'])).fetchall()
    now=datetime.now(timezone.utc)
    members=[]
    for row in rows:
        fetched=datetime.fromisoformat(row['fetched_at']) if row['fetched_at'] else None
        fresh=fetched is not None and fetched.tzinfo is not None and 0<=(now-fetched).total_seconds()<=MAX_METADATA_AGE.total_seconds()
        members.append(AssociatedTMDB(tmdbId=row['tmdb_id'],title=row['title'] or f"TMDB {row['tmdb_id']}",
            primary=row['tmdb_id']==series['primary_tmdb_id'],metadataComplete=bool(row['complete']),metadataFresh=fresh,
            metadataFetchedAt=row['fetched_at'],nativeEpisodeCount=row['native_count'],mappedEpisodeCount=row['mapped_count']))
    enabled=execution_supported and EpisodeIdentityStore(conn).execution_enabled()
    return EpisodeWorkView(seriesId=series['id'],requestedTmdbId=tmdb_id,primaryTmdbId=series['primary_tmdb_id'],revision=series['revision'],
        executionState=(series['execution_state'] or 'preparing') if enabled else 'disabled',executionSupported=execution_supported,
        commandsEnabled=commands_enabled,members=members,associations=[AssociationSummary(id=row['id'],primaryTmdbId=row['primary_tmdb_id'],
            secondaryTmdbId=row['secondary_tmdb_id'],revision=row['revision'],state=row['state']) for row in links[:100]],associationsTruncated=len(links)>100)

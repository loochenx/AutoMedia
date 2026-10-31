"""Keyset pages of observed native coordinates; no inferred gaps or I/O."""
import base64
from datetime import datetime,timezone
import json
import sqlite3
from typing import Literal

from app.contracts.episode_api import NativeEpisodeOutput
from app.contracts.episode_associations import NativeEpisodeItem,NativeEpisodePage
from app.contracts.episode_identity import EpisodeIdentityError,canonical_json,digest
from app.contracts.episode_metadata import MAX_METADATA_AGE
from .projection import project_targets


def native_page(conn: sqlite3.Connection,tmdb_id: int, *, cursor: str | None=None,limit: int=20,
                season: int | None=None,episode: int | None=None) -> NativeEpisodePage:
    if not conn.in_transaction:raise RuntimeError('native_episode_requires_snapshot')
    if type(limit) is not int or not 1<=limit<=50:raise EpisodeIdentityError('native_page_limit_invalid')
    work=conn.execute('''SELECT s.id,s.primary_tmdb_id,s.revision,h.revision metadata_revision,h.snapshot_id,p.complete,p.fetched_at
        FROM episode_external_series e JOIN episode_series s ON s.id=e.series_id
        LEFT JOIN episode_provider_head h ON h.tmdb_id=e.tmdb_id LEFT JOIN episode_provider_snapshot p ON p.id=h.snapshot_id
        WHERE e.tmdb_id=?''',(tmdb_id,)).fetchone()
    if work is None:raise KeyError(tmdb_id)
    scope=digest([tmdb_id,work['revision'],work['snapshot_id'],season,episode])
    after=(-1,-1)
    if cursor:
        try:
            if len(cursor)>512:raise ValueError
            value=json.loads(base64.b64decode(cursor+'='*(-len(cursor)%4),altchars=b'-_',validate=True))
            if (not isinstance(value,list) or len(value)!=3 or value[0]!=scope
                    or any(type(n) is not int or not 0<=n<2**63 for n in value[1:])):raise ValueError
            after=tuple(value[1:])
        except (ValueError,TypeError,UnicodeError):raise EpisodeIdentityError('native_page_cursor_changed') from None
    rows=conn.execute('''SELECT f.*,a.episode_id,a.state alias_state,a.tmdb_episode_id,i.error_code
        FROM episode_provider_episode f LEFT JOIN episode_external_alias a
          ON a.tmdb_id=f.tmdb_id AND a.season=f.season AND a.episode=f.episode
        LEFT JOIN episode_mapping_issue i ON i.tmdb_id=f.tmdb_id AND i.season=f.season AND i.episode=f.episode AND i.state='open'
        WHERE f.snapshot_id=? AND (? IS NULL OR f.season=?) AND (? IS NULL OR f.episode=?)
        AND (f.season,f.episode)>(?,?) ORDER BY f.season,f.episode LIMIT ?''',
        (work['snapshot_id'],season,season,episode,episode,*after,limit+1)).fetchall()
    more=len(rows)>limit;rows=rows[:limit]
    valid={r['episode_id'] for r in rows if r['state']=='observed' and r['provider_id'] is not None
           and r['alias_state']=='active' and r['provider_id']==r['tmdb_episode_id']}
    targets=project_targets(conn,valid)
    items=[]
    state: Literal['mapped','unmapped','conflict','pending']
    for row in rows:
        target=targets.get(row['episode_id']) if (row['state']=='observed' and row['provider_id'] is not None
            and row['alias_state']=='active' and row['provider_id']==row['tmdb_episode_id']) else None
        if row['state']=='conflict' or row['alias_state']=='conflict' or row['error_code'] and row['error_code']!='provider_episode_id_missing':
            state,reason='conflict',row['error_code'] or 'native_coordinate_conflict'
        elif target is None:
            state,reason='pending','native_identity_pending'
        elif target.output is None:
            state,reason='unmapped','native_output_coordinate_missing'
        else:state,reason='mapped','resolved'
        items.append(NativeEpisodeItem(native=NativeEpisodeOutput(tmdbId=tmdb_id,season=row['season'],episode=row['episode']),
            title=row['title'],airDate=row['air_date'],mappingState=state,reason=reason,target=target))
    fetched=datetime.fromisoformat(work['fetched_at']) if work['fetched_at'] else None
    age=datetime.now(timezone.utc)-fetched if fetched is not None and fetched.tzinfo else None
    next_cursor=base64.urlsafe_b64encode(canonical_json([scope,rows[-1]['season'],rows[-1]['episode']]).encode()).decode().rstrip('=') if more else None
    return NativeEpisodePage(tmdbId=tmdb_id,primaryTmdbId=work['primary_tmdb_id'],workRevision=work['revision'],
        metadataRevision=work['metadata_revision'] or 0,metadataFresh=age is not None and 0<=age.total_seconds()<=MAX_METADATA_AGE.total_seconds(),
        metadataComplete=bool(work['complete']),items=items,nextCursor=next_cursor)

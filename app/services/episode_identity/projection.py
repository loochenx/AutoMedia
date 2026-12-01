"""Bounded presentation of finite indices, separate from source interpretation."""
import sqlite3

from app.contracts.episode_api import EpisodeCoordinate,EpisodeNumberingTarget,NativeEpisodeOutput
from app.contracts.episode_identity import EpisodeIdentityError


def project_targets(conn: sqlite3.Connection,episode_ids: set[str]) -> dict[str,EpisodeNumberingTarget]:
    if not conn.in_transaction:raise RuntimeError('episode_projection_requires_snapshot')
    if len(episode_ids)>1000:raise EpisodeIdentityError('episode_projection_limit')
    native: dict[str,list[NativeEpisodeOutput]]={}
    indices: dict[str,list[sqlite3.Row]]={}
    identifiers=sorted(episode_ids)
    for offset in range(0,len(identifiers),400):
        batch=identifiers[offset:offset+400];marks=','.join('?' for _ in batch)
        for row in conn.execute(f'''SELECT a.episode_id,a.tmdb_id,a.season,a.episode FROM episode_external_alias a
            JOIN episode_identity e ON e.id=a.episode_id JOIN episode_series s ON s.id=e.series_id
            WHERE a.episode_id IN({marks}) AND a.tmdb_id=s.primary_tmdb_id AND a.state='active' ''',batch):
            native.setdefault(row['episode_id'],[]).append(NativeEpisodeOutput(tmdbId=row['tmdb_id'],season=row['season'],episode=row['episode']))
        for row in conn.execute(f'''SELECT v.*,s.primary_tmdb_id,choice.variant_id selected_variant FROM episode_index_variant v
            JOIN episode_series s ON s.active_snapshot_id=v.snapshot_id LEFT JOIN episode_index_selection choice
            ON choice.series_id=s.id AND choice.scheme=v.scheme WHERE v.episode_id IN({marks})''',batch):
            indices.setdefault(row['episode_id'],[]).append(row)
        missing=[identifier for identifier in batch if identifier not in indices]
        if missing:
            absent=','.join('?' for _ in missing)
            for row in conn.execute(f'''SELECT v.*,'approved' variant_id,NULL selected_variant,s.primary_tmdb_id FROM episode_index_entry v
                JOIN episode_series s ON s.active_snapshot_id=v.snapshot_id WHERE v.episode_id IN({absent})''',missing):
                indices.setdefault(row['episode_id'],[]).append(row)
    result={}
    for identifier in identifiers:
        coordinates={}
        for scheme in ('continuous','seasonal'):
            rows=[row for row in indices.get(identifier,[]) if row['scheme']==scheme]
            selected={row['selected_variant'] for row in rows if row['selected_variant'] is not None}
            if selected:
                rows=[row for row in rows if row['variant_id'] in selected]
            else:
                primary=[row for row in rows if row['variant_id']==f"native:{row['primary_tmdb_id']}"]
                groups=[row for row in rows if not row['variant_id'].startswith('native:')]
                # Related entries' local native numbers are source interpretations,
                # not additional canonical continuous/seasonal display coordinates.
                rows=(primary or groups) if scheme=='continuous' else (groups or primary)
            coordinates[scheme]=[EpisodeCoordinate(season=s,episode=e) for s,e in sorted({(r['season'],r['episode']) for r in rows})]
        outputs=native.get(identifier,[])
        result[identifier]=EpisodeNumberingTarget(episodeId=identifier,output=outputs[0] if len(outputs)==1 else None,
            continuous=coordinates['continuous'],seasonal=coordinates['seasonal'])
    return result

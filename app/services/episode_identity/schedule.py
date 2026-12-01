"""The current provider observation wins over the old schedule cache."""
import json
import sqlite3

from app.contracts.episodes import AirState,schedule_state


def episode_air_state(conn: sqlite3.Connection,episode_id: str,tmdb_id: int,season: int,episode: int) -> AirState:
    snapshot=conn.execute('''SELECT s.manifest_json FROM episode_identity e JOIN episode_series w ON w.id=e.series_id
        JOIN episode_index_snapshot s ON s.id=w.active_snapshot_id AND s.state='published' WHERE e.id=?''',(episode_id,)).fetchone()
    if not snapshot:
        return AirState.UNKNOWN
    if json.loads(snapshot['manifest_json']).get('schema')==2:
        date=conn.execute('''SELECT p.air_date FROM episode_provider_head h JOIN episode_provider_episode p
            ON p.snapshot_id=h.snapshot_id AND p.tmdb_id=h.tmdb_id
            JOIN episode_external_alias a ON a.tmdb_id=p.tmdb_id AND a.season=p.season AND a.episode=p.episode
            WHERE p.tmdb_id=? AND p.season=? AND p.episode=? AND p.state='observed'
              AND a.state='active' AND a.tmdb_episode_id=p.provider_id AND a.episode_id=?''',
            (tmdb_id,season,episode,episode_id)).fetchone()
    else:
        date=conn.execute('SELECT air_date FROM tmdb_episode_cache WHERE tmdb_id=? AND season=? AND episode=?',
                          (tmdb_id,season,episode)).fetchone()
    return schedule_state(date['air_date'] if date else None)

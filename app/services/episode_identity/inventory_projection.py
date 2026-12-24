"""Project the same verified file into library and subscription namespaces."""

import sqlite3


def projection_enabled(conn: sqlite3.Connection, tmdb_id: int | None = None) -> bool:
    return conn.execute("""SELECT 1 FROM episode_external_series
        WHERE (? IS NULL OR tmdb_id=?) LIMIT 1""", (tmdb_id, tmdb_id)).fetchone() is not None


_READY = '''SELECT r.binding_version,r.published_scan_id FROM asset_root r
    JOIN asset_scan s ON s.id=r.published_scan_id AND s.root_id=r.id
    JOIN episode_inventory_backfill b ON b.root_id=r.id AND b.scan_id=s.id
    WHERE r.id=:root AND {health} AND s.status='published'
    AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq
    AND b.completed_at IS NOT NULL'''


def _ready_sql(display_previous: bool) -> str:
    # Only the subscription display reader may bind a prior generation. Never
    # loosen the authority check used by dispatch, reconciliation or adoption.
    health = ("r.health='incomplete' AND r.reason='scan_running' AND s.id=:display_scan"
              if display_previous else "r.health='healthy'")
    strict = _READY.format(health=health)
    if not display_previous:
        return strict
    # This UNION is unreachable from all authoritative readers. It only authorizes
    # generation-bound UI facts while the new strict projection is still pending.
    return strict + """ UNION ALL SELECT r.binding_version,r.published_scan_id FROM asset_root r
        JOIN inventory_display_evidence d ON d.root_id=r.id AND d.display_scan=r.published_scan_id
        JOIN asset_scan s ON s.id=d.display_scan AND s.root_id=r.id AND s.status='published'
        JOIN episode_inventory_backfill b ON b.root_id=r.id AND
            ((b.scan_id=d.verified_scan AND b.completed_at IS NOT NULL) OR
             (b.scan_id=d.display_scan AND b.completed_at IS NULL))
        WHERE r.id=:root AND r.health='healthy' AND d.display_scan=:display_scan
        AND NOT EXISTS (SELECT 1 FROM media_asset a WHERE a.root_id=r.id AND a.state='present'
                        AND a.last_seen_scan_id IS NOT d.display_scan)
        AND d.verified_scan!=d.display_scan AND d.binding_version=r.binding_version AND d.change_seq=r.change_seq
        AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq"""


def projection_ready(conn: sqlite3.Connection, root_id: str) -> bool:
    return conn.execute(_ready_sql(False), {'root': root_id}).fetchone() is not None


_OUTPUT_JOINS = '''JOIN episode_external_series member ON member.tmdb_id=native.tmdb_id
    JOIN episode_identity e ON e.id=native.episode_id AND e.series_id=member.series_id
    JOIN episode_series series ON series.id=e.series_id
    JOIN episode_external_alias output ON output.episode_id=e.id AND output.tmdb_id=series.primary_tmdb_id
        AND output.state='active' AND (output.season=0)=(native.season=0)'''
_OUTPUT_UNIQUE = '''NOT EXISTS (SELECT 1 FROM episode_external_alias other WHERE other.episode_id=e.id
    AND other.tmdb_id=output.tmdb_id AND other.state='active'
    AND (other.season!=output.season OR other.episode!=output.episode))
    AND NOT EXISTS (SELECT 1 FROM episode_content_redirect redirect WHERE redirect.episode_id=e.id AND redirect.state='active')'''


def catalog_coordinates(conn: sqlite3.Connection, tmdb_id: int | None = None, *,
                        requested_tmdb_id: int | None = None) -> dict[tuple[int,int,int],tuple[int,int,int]]:
    """Translate each known demand coordinate after applying its original scope."""
    if not projection_enabled(conn, requested_tmdb_id if requested_tmdb_id is not None else tmdb_id):
        return {}
    target = 'AND output.tmdb_id=?' if tmdb_id is not None else ''
    requested = 'AND native.tmdb_id=?' if requested_tmdb_id is not None else ''
    params = tuple(value for value in (tmdb_id, requested_tmdb_id) if value is not None)
    return {(row[0],row[1],row[2]):(row[3],row[4],row[5]) for row in conn.execute(f'''SELECT
        native.tmdb_id,native.season,native.episode,output.tmdb_id,output.season,output.episode
        FROM episode_external_alias native {_OUTPUT_JOINS}
        WHERE native.state='active' AND {_OUTPUT_UNIQUE} {target} {requested}''', params)}


def previous_projection_ready(conn: sqlite3.Connection, root_id: str, scan_id: str) -> bool:
    return conn.execute(_ready_sql(True), {'root': root_id, 'display_scan': scan_id}).fetchone() is not None


def inventory_projection(*, request_coordinates: bool, filter_tmdb: bool, display_previous: bool = False) -> str:
    """Append an inventory relation to the current catalog's verified rows.

    Raw observations and physical versions keep their identities. Only a
    current, unambiguous native mapping can change the logical projection.
    """
    requested_join = ''
    tmdb, season, episode = 'm.output_tmdb_id', 'm.output_season', 'm.output_episode'
    if request_coordinates:
        tmdb_filter = 'AND requested.tmdb_id=:tmdb_id' if filter_tmdb else ''
        requested_join = f'''LEFT JOIN episode_external_alias requested ON requested.episode_id=m.episode_id
            AND requested.state='active' AND (requested.season=0)=(m.output_season=0) {tmdb_filter}
            AND EXISTS (SELECT 1 FROM episode_external_series member
                        WHERE member.tmdb_id=requested.tmdb_id AND member.series_id=m.series_id)
            AND NOT EXISTS (SELECT 1 FROM episode_external_alias other WHERE other.episode_id=requested.episode_id
                AND other.tmdb_id=requested.tmdb_id AND other.state='active'
                AND (other.season!=requested.season OR other.episode!=requested.episode))'''
        tmdb, season, episode = 'requested.tmdb_id', 'requested.season', 'requested.episode'
    return f''', ready_binding AS ({_ready_sql(display_previous)}), mapped AS (
        SELECT v.id, e.id episode_id, e.series_id, output.tmdb_id output_tmdb_id,
               output.season output_season, output.episode output_episode
        FROM ready_binding b JOIN verified v ON v.last_seen_scan_id=b.published_scan_id AND v.kind='tv'
        JOIN episode_inventory_asset p ON p.asset_version_id=v.version_id AND p.binding_version=b.binding_version
            AND p.tmdb_id=v.tmdb_id AND p.season=v.season AND p.episode=v.episode AND p.sha256=v.sha256
        JOIN episode_external_alias native ON native.tmdb_id=p.tmdb_id AND native.season=p.season
            AND native.episode=p.episode AND native.state='active'
        {_OUTPUT_JOINS}
        WHERE {_OUTPUT_UNIQUE}
        AND NOT EXISTS (SELECT 1 FROM episode_asset_identity prior WHERE prior.asset_version_id=v.version_id
            AND prior.episode_id!=e.id AND NOT EXISTS (SELECT 1 FROM episode_content_redirect redirect
                WHERE redirect.episode_id=prior.episode_id AND redirect.canonical_episode_id=e.id AND redirect.state='active'))
    ), inventory AS (
        SELECT v.id,v.path,v.version_id,v.last_seen_scan_id,v.kind,v.sha256,v.ownership,v.category,v.metadata_json,
            v.tmdb_id native_tmdb_id,
            COALESCE({tmdb},v.tmdb_id) tmdb_id, COALESCE({season},v.season) season, COALESCE({episode},v.episode) episode,
            COALESCE(m.output_tmdb_id,v.tmdb_id) output_tmdb_id, COALESCE(m.output_season,v.season) output_season,
            COALESCE(m.output_episode,v.episode) output_episode, m.series_id, m.episode_id
        FROM verified v LEFT JOIN mapped m ON m.id=v.id {requested_join}
    )'''

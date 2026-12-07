"""Root-scoped library facts. No 播放器, filesystem I/O or missing-file authority."""

from datetime import datetime
import json
from pathlib import PurePosixPath
import sqlite3

from app.services.filesystem_catalog.query import CatalogQuery
from app.services.episode_identity.inventory_projection import inventory_projection, projection_enabled, projection_ready


# Current scan observations can carry newer facts than the deduplicated version.
# Malformed identity fields remain unresolved rather than being coerced to IDs.
# A JSON pair keeps scan/path keys exact without SQLite's row-value IN null scan.
def library_source(*, identity_filters: tuple[str, ...] = (), asset_id_filter: bool = False,
                   related_tmdb_filter: bool = False, asset_ids_filter: bool = False) -> str:
    if set(identity_filters) - {"kind", "tmdb_id"}:
        raise ValueError("invalid_identity_filter")
    where = " AND ".join(f"json_extract(data,'$.identity.{field}')=:{field}" for field in identity_filters) or "1=1"
    if related_tmdb_filter:
        where += """ AND (json_extract(data,'$.identity.tmdb_id')=:tmdb_id OR
            (json_extract(data,'$.identity.kind')='tv' AND json_extract(data,'$.identity.tmdb_id') IN (
                SELECT related.tmdb_id FROM episode_external_series requested JOIN episode_external_series related
                ON related.series_id=requested.series_id WHERE requested.tmdb_id=:tmdb_id)))"""
    observation_sql = """CASE WHEN json_valid(COALESCE(o.observation_json,v.observation_json))
        THEN COALESCE(o.observation_json,v.observation_json) ELSE '{}' END"""
    asset_filter = 'AND a.id=:asset_id' if asset_id_filter else ''
    if asset_ids_filter:
        asset_filter += ' AND a.id IN (SELECT value FROM json_each(:asset_ids))'
    return f"""
WITH issue_paths AS MATERIALIZED (
    SELECT DISTINCT i.scan_id,i.path FROM asset_scan_issue i
    JOIN (SELECT DISTINCT last_seen_scan_id FROM media_asset WHERE root_id=:root) s
      ON s.last_seen_scan_id=i.scan_id
), observations AS (
    SELECT a.id,a.path,a.current_version_id,a.state,a.last_seen_scan_id,
           {observation_sql} AS data,
           v.id AS version_id,
           json_array(a.last_seen_scan_id,a.path) IN (SELECT json_array(scan_id,path) FROM issue_paths) AS has_issue
    FROM media_asset a
    LEFT JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
    LEFT JOIN asset_scan_observation o ON o.scan_id=a.last_seen_scan_id AND o.path=a.path
    WHERE a.root_id=:root {asset_filter}
), parsed AS MATERIALIZED (
    SELECT id,path,current_version_id,state,last_seen_scan_id,version_id,has_issue,
           json_extract(data,'$.identity.kind') AS kind,
           json_extract(data,'$.identity.tmdb_id') AS tmdb_id,
           json_extract(data,'$.identity.season') AS season,
           json_extract(data,'$.identity.episode') AS episode,
           json_type(data,'$.identity.tmdb_id') AS tmdb_type,
           json_type(data,'$.identity.season') AS season_type,
           json_type(data,'$.identity.episode') AS episode_type,
           json_extract(data,'$.status') AS observation_status,
           json_extract(data,'$.path') AS observation_path,
           json_extract(data,'$.sha256') AS sha256,
           json_extract(data,'$.ownership') AS ownership,
           json_extract(data,'$.metadata') AS metadata_json,
           CASE WHEN instr(path,'/')>0 THEN substr(path,1,instr(path,'/')-1) END AS category
    FROM observations WHERE {where}
), facts AS (
    SELECT *,COALESCE(
        state='present' AND version_id IS NOT NULL AND has_issue=0
        AND observation_status='verified' AND observation_path=path
        AND tmdb_type='integer' AND tmdb_id>0
        AND ((kind='movie' AND season IS NULL AND episode IS NULL)
             OR (kind='tv' AND season_type='integer'
                 AND season>=0 AND episode_type='integer' AND episode>0)),0
    ) AS eligible FROM parsed
), verified AS (SELECT * FROM facts WHERE eligible=1)
"""


SOURCE = library_source()


class AssetLibraryQuery:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.catalog = CatalogQuery(conn)

    def _envelope(self, root_id: str, now: datetime | None) -> dict:
        root = self.catalog.root(root_id, now=now)
        return {
            "root": root, "mode": "filesystem", "source": "filesystem_catalog",
            "automation_enabled": False, "can_assert_missing": False,
            "snapshot": {field: root[field] for field in (
                "id", "published_scan_id", "binding_version", "change_seq", "last_complete_at",
            )},
        }

    @staticmethod
    def _filters(kind: str | None, tmdb_id: int | None, category: str | None = None) -> tuple[str, dict]:
        if kind not in {None, "movie", "tv"} or (tmdb_id is not None and (type(tmdb_id) is not int or tmdb_id <= 0)):
            raise ValueError("invalid_media_identity")
        fields = {"kind": kind, "tmdb_id": tmdb_id, "category": category}
        values = {key: value for key, value in fields.items() if value is not None}
        where = " AND ".join(f"{key}=:{key}" for key in values) or "1=1"
        return where, values

    @staticmethod
    def _page(limit: int, offset: int) -> tuple[int, int]:
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("invalid_page")
        return limit, offset

    def _rows(self, tail: str, params: dict, *, source: str = SOURCE) -> list[dict]:
        return [dict(row) for row in self.conn.execute(source + tail, params)]

    def _source(self, params: dict) -> tuple[str,str]:
        if (params.get('kind') != 'movie' and projection_enabled(self.conn,params.get('tmdb_id'))
                and projection_ready(self.conn,params['root'])):
            filtered = 'tmdb_id' in params
            base = library_source(identity_filters=('kind',) if params.get('kind') else (),related_tmdb_filter=filtered)
            return base+inventory_projection(request_coordinates=filtered,filter_tmdb=filtered), 'inventory'
        return SOURCE,'verified'

    @staticmethod
    def _media(row: dict) -> dict:
        parts = PurePosixPath(row["representative_path"]).parts
        row["label"] = parts[1] if len(parts) > 2 else PurePosixPath(row["representative_path"]).stem
        row["label_source"] = "path"  # Display fallback, never identity evidence.
        row["categories"] = json.loads(row["categories"])
        row["status"] = "indexed"
        return row

    def media_page(self, root_id: str, *, kind: str | None = None, tmdb_id: int | None = None,
                   category: str | None = None, limit: int = 50, offset: int = 0,
                   now: datetime | None = None) -> dict:
        limit, offset = self._page(limit, offset)
        where, values = self._filters(kind, tmdb_id, category)
        params = {"root": root_id, **values}
        with self.catalog.snapshot():
            result = self._envelope(root_id, now)
            source, relation = self._source(params)
            grouped = 'output_tmdb_id' if relation == 'inventory' else 'tmdb_id'
            season = 'output_season' if relation == 'inventory' else 'season'
            episode = 'output_episode' if relation == 'inventory' else 'episode'
            representative = ('COALESCE(min(CASE WHEN native_tmdb_id=output_tmdb_id THEN path END),min(path))'
                              if relation == 'inventory' else 'min(path)')
            rows = self._rows(f"""
                SELECT kind,{grouped} tmdb_id,count(*) AS file_count,count(*) OVER() AS total,
                       count(DISTINCT CASE WHEN kind='tv' THEN printf('%d:%d',{season},{episode}) END) AS episode_count,
                       json_group_array(DISTINCT category) AS categories,{representative} AS representative_path
                FROM {relation} WHERE {where} GROUP BY kind,{grouped}
                ORDER BY kind,{grouped} LIMIT :limit OFFSET :offset
            """, {**params, "limit": limit, "offset": offset},source=source)
            total = rows[0]["total"] if rows else self._rows(
                f"SELECT count(*) AS n FROM (SELECT kind,{grouped} FROM {relation} WHERE {where} GROUP BY kind,{grouped})", params,source=source,
            )[0]["n"]
            for row in rows:
                row.pop("total")
            return {**result, "items": [self._media(row) for row in rows], "total": total,
                    "limit": limit, "offset": offset}

    def stats(self, root_id: str, *, now: datetime | None = None) -> dict:
        with self.catalog.snapshot():
            result = self._envelope(root_id, now)
            totals = self._rows("""
                SELECT count(*) AS file_count,COALESCE(sum(eligible),0) AS verified_file_count,
                       COALESCE(sum(state='present' AND eligible=0),0) AS unresolved_file_count,
                       COALESCE(sum(state!='present'),0) AS nonpresent_file_count,
                       count(DISTINCT CASE WHEN eligible=1 AND kind='movie' THEN tmdb_id END) AS movie_count,
                       count(DISTINCT CASE WHEN eligible=1 AND kind='tv' THEN tmdb_id END) AS tv_count,
                       count(DISTINCT CASE WHEN eligible=1 AND kind='tv' THEN printf('%d:%d:%d',tmdb_id,season,episode) END) AS episode_count,
                       count(DISTINCT CASE WHEN eligible=1 AND kind='tv' AND season=0 THEN printf('%d:%d',tmdb_id,episode) END) AS special_episode_count
                FROM facts
            """, {"root": root_id})[0]
            source, relation = self._source({'root':root_id})
            if relation == 'inventory':
                logical = self._rows('''SELECT count(DISTINCT CASE WHEN kind='tv' THEN tmdb_id END) tv_count,
                    count(DISTINCT CASE WHEN kind='tv' THEN printf('%d:%d:%d',tmdb_id,season,episode) END) episode_count,
                    count(DISTINCT CASE WHEN kind='tv' AND season=0 THEN printf('%d:%d',tmdb_id,episode) END) special_episode_count
                    FROM inventory''', {'root':root_id},source=source)[0]
                totals.update(logical)
            return {**result, **totals, "media_count": totals["movie_count"] + totals["tv_count"],
                    "additional_version_count": totals["verified_file_count"] - totals["movie_count"] - totals["episode_count"]}

    def episodes(self, root_id: str, tmdb_id: int, *, season: int | None = None,
                 limit: int = 100, offset: int = 0, now: datetime | None = None) -> dict:
        limit, offset = self._page(limit, offset)
        where, values = self._filters("tv", tmdb_id)
        if season is not None:
            if type(season) is not int or season < 0:
                raise ValueError("invalid_season")
            where += " AND season=:season"
            values["season"] = season
        params = {"root": root_id, **values}
        with self.catalog.snapshot():
            result = self._envelope(root_id, now)
            source, relation = self._source(params)
            rows = self._rows(f"""
                SELECT season,episode,count(*) AS file_count,count(*) OVER() AS total FROM {relation} WHERE {where}
                GROUP BY season,episode ORDER BY season,episode LIMIT :limit OFFSET :offset
            """, {**params, "limit": limit, "offset": offset},source=source)
            total = rows[0]["total"] if rows else self._rows(
                f"SELECT count(*) AS n FROM (SELECT season,episode FROM {relation} WHERE {where} GROUP BY season,episode)", params,source=source,
            )[0]["n"]
            for row in rows:
                row.pop("total")
            return {**result, "items": [{**row, "status": "indexed"} for row in rows],
                    "total": total, "limit": limit, "offset": offset}

    def files(self, root_id: str, kind: str, tmdb_id: int, *, limit: int = 100, offset: int = 0,
              now: datetime | None = None) -> dict:
        limit, offset = self._page(limit, offset)
        where, values = self._filters(kind, tmdb_id)
        params = {"root": root_id, **values}
        with self.catalog.snapshot():
            result = self._envelope(root_id, now)
            source, relation = self._source(params)
            rows = self._rows(f"""
                SELECT id,version_id,path,kind,tmdb_id,season,episode,last_seen_scan_id,count(*) OVER() AS total,
                       sha256,ownership
                FROM {relation} WHERE {where} ORDER BY path,id LIMIT :limit OFFSET :offset
            """, {**params, "limit": limit, "offset": offset},source=source)
            total = rows[0]["total"] if rows else self._rows(f"SELECT count(*) AS n FROM {relation} WHERE {where}", params,source=source)[0]["n"]
            for row in rows:
                row.pop("total")
            return {**result, "items": rows, "total": total, "limit": limit, "offset": offset}

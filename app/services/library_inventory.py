"""Select one inventory source; unavailable local facts never fall back to 播放器."""

import base64
import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Tuple

from app.api_utils import public_poster_url
from app.domain import FINISHED_STATE_VALUES, library_snapshot_status
from app.pipeline_store import iso, utcnow
from app.episode_store import EpisodeCache
from app.contracts.episodes import AirState, schedule_state
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.library import library_source
from app.services.filesystem_catalog.projection import ObservationProjection, project_observation
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore
from app.services.episode_identity.inventory_projection import catalog_coordinates, inventory_projection, projection_enabled, projection_ready


class InventoryUnavailable(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__('正在核对当前库存的剧集编号，请稍后重试' if code == 'identity_inventory_backfill_pending'
                         else '本地库存暂不可用，请检查媒体目录并重新扫描')


def inventory_config(value: Any) -> dict:
    if value is None:
        return {"source": "filesystem"}
    if not isinstance(value, dict) or set(value) - {"source", "rootId", "bindingVersion"}:
        raise ValueError("库存配置无效")
    if value == {"source": "filesystem"}:
        return dict(value)
    if (value.get("source") != "filesystem" or not isinstance(value.get("rootId"), str)
            or not value["rootId"] or type(value.get("bindingVersion")) is not int
            or value["bindingVersion"] < 1):
        raise ValueError("请选择已登记的本地媒体目录")
    return dict(value)


class FilesystemLibrary(EpisodeCache):
    """Business read model over one complete, bound local asset generation."""

    def __init__(self, conn: sqlite3.Connection, root_id: str, binding_version: int,
                 configured_path: str):
        self.conn = conn
        self.root_id = root_id
        self.binding_version = binding_version
        self.configured_path = configured_path
        self.catalog = CatalogQuery(conn)

    def require_current(self) -> dict:
        try:
            state = self.catalog.root(self.root_id, include_local_changes=False)
            if state["inventory_state"] != "current" or state["health"] != "healthy":
                raise InventoryUnavailable("inventory_not_current")
            self._require_binding()
            return state
        except (CatalogStateError, CatalogReadError, OSError):
            raise InventoryUnavailable("inventory_binding_unavailable") from None

    def _require_binding(self) -> None:
        try:
            root = CatalogStore(self.conn).root(self.root_id)
            if root["binding_version"] != self.binding_version or root["path"] != self.configured_path:
                raise InventoryUnavailable("inventory_not_current")
            with RootReader(Path(root["path"])) as reader:
                verify_binding(reader, root)
        except (CatalogStateError, CatalogReadError, OSError):
            raise InventoryUnavailable("inventory_binding_unavailable") from None

    def facts(self) -> dict:
        state = self.require_current()
        return {"source": "filesystem", "rootId": self.root_id,
                "scanId": state["published_scan_id"], "bindingVersion": self.binding_version,
                "state": "current", "syncedAt": state["last_complete_at"]}

    def _files(self, kind: str | None = None, tmdb_id: int | None = None) -> list[dict]:
        self.require_current()
        return self._query_files(kind, tmdb_id)

    def _query_files(self, kind: str | None = None, tmdb_id: int | None = None) -> list[dict]:
        filters = {"kind": kind, "tmdb_id": tmdb_id}
        values = {k: v for k, v in filters.items() if v is not None}
        where = " AND ".join(f"{key}=:{key}" for key in values) or "1=1"
        source = library_source(identity_filters=tuple(values))
        return [dict(row) for row in self.conn.execute(source + f"""
            SELECT * FROM verified
            WHERE {where} ORDER BY path,id
        """, {"root": self.root_id, **values})]

    def verified_files(self, kind: str, tmdb_id: int, *, use_episode_identity: bool = False) -> list[dict]:
        if not use_episode_identity:
            return self._files(kind,tmdb_id)
        with self.catalog.snapshot():
            self.require_current()
            projected = self._projected_files(kind,tmdb_id)
            return projected if projected is not None else self._query_files(kind,tmdb_id)

    def _projected_files(self, kind: str | None = None, tmdb_id: int | None = None,
                         *, all_request_coordinates: bool = False) -> list[dict] | None:
        if kind == 'movie' or not projection_enabled(self.conn, None if all_request_coordinates else tmdb_id):
            return None
        if not projection_ready(self.conn, self.root_id):
            raise InventoryUnavailable('identity_inventory_backfill_pending')
        values = {key: value for key, value in {'kind':kind, 'tmdb_id':tmdb_id}.items() if value is not None}
        where = ' AND '.join(f'{key}=:{key}' for key in values) or '1=1'
        source = library_source(identity_filters=('kind',) if kind else (),related_tmdb_filter=tmdb_id is not None) + inventory_projection(
            request_coordinates=all_request_coordinates or tmdb_id is not None, filter_tmdb=tmdb_id is not None,
        )
        return [dict(row) for row in self.conn.execute(source + f'''SELECT * FROM inventory WHERE {where}
            ORDER BY native_tmdb_id!=output_tmdb_id,path,id''', {'root':self.root_id, **values})]

    def presence_snapshot(self, poster_keys: set[tuple[str, int]]) -> tuple[dict, dict[tuple[str, int], set[tuple[int, int]]], dict[tuple[str, int], str]]:
        """Read presence and representative posters from one healthy generation."""
        with self.catalog.snapshot():
            state = self.require_current()
            presence: dict[tuple[str, int], set[tuple[int, int]]] = {}
            representatives: dict[tuple, dict] = {}
            projected = self._projected_files(all_request_coordinates=True)
            if projected is None:
                for row, data in self._presence_rows():
                    assert data.identity is not None
                    kind, tmdb, season, episode = data.identity
                    key = kind, tmdb
                    if key in poster_keys and key not in representatives:
                        representatives[key] = self._display_row(row, data)
                    presence.setdefault(key, set()).add((season or 0, episode or 0))
            else:
                for file in projected:
                    key = file['kind'], file['tmdb_id']
                    if key in poster_keys and key not in representatives:
                        representatives[key] = file
                    presence.setdefault(key, set()).add((file['season'] or 0, file['episode'] or 0))
            posters = {(item['kind'], item['tmdb_id']):item['poster_url']
                for item in self._media_rows(list(representatives.values()), state)}
            return state, presence, posters

    def _presence_rows(self) -> Iterator[tuple[sqlite3.Row, ObservationProjection]]:
        rows = self.conn.execute("""
            WITH issue_paths AS MATERIALIZED (
                SELECT DISTINCT i.scan_id,i.path FROM asset_scan_issue i
                JOIN (SELECT DISTINCT last_seen_scan_id FROM media_asset WHERE root_id=:root) s
                    ON s.last_seen_scan_id=i.scan_id
            )
            SELECT a.id,a.path,a.last_seen_scan_id,v.id AS version_id,
                   COALESCE(o.observation_json,v.observation_json) AS observation_json,
                   json_array(a.last_seen_scan_id,a.path) IN
                       (SELECT json_array(scan_id,path) FROM issue_paths) AS has_issue
            FROM media_asset a
            LEFT JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
            LEFT JOIN asset_scan_observation o ON o.scan_id=a.last_seen_scan_id AND o.path=a.path
            WHERE a.root_id=:root AND a.state='present' ORDER BY a.path
        """, {"root": self.root_id})
        for row in rows:
            data = project_observation(row["observation_json"])
            if data.identity is None:
                raise InventoryUnavailable("inventory_identity_unavailable")
            if (not row["version_id"] or row["has_issue"]
                    or data.status != "verified" or data.path != row["path"]):
                raise InventoryUnavailable("inventory_identity_unavailable")
            yield row, data

    @staticmethod
    def _display_row(row: sqlite3.Row, data: ObservationProjection) -> dict:
        assert data.identity is not None
        kind, tmdb, season, episode = data.identity
        return {"id":row["id"], "path":row["path"], "version_id":row["version_id"],
            "metadata_json":data.metadata_json, "display_fields":data.display_fields,
            "kind":kind, "tmdb_id":tmdb, "season":season, "episode":episode,
            "category":row["path"].partition("/")[0] if "/" in row["path"] else None}

    @staticmethod
    def _metadata(row: dict) -> dict:
        if row.get("display_fields") is not None:
            return dict(row["display_fields"])
        try:
            value = json.loads(row.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _number(value: Any) -> int | None:
        raw = str(value or "")
        return int(raw) if raw.isdigit() and 0 < int(raw) < 10000 else None

    def media(self) -> list[dict]:
        with self.catalog.snapshot():
            state = self.require_current()
            return self._media_rows(self._query_media(), state)

    def _query_media(self, kind: str | None = None, tmdb_id: int | None = None) -> list[dict]:
        groups: dict[tuple, dict] = {}
        files = self._projected_files(kind, tmdb_id)
        if files is None and tmdb_id is not None:
            files = self._query_files(kind, tmdb_id)
        if files is None:
            for row, data in self._presence_rows():
                assert data.identity is not None
                media_kind, tmdb, season, episode = data.identity
                if kind is not None and media_kind != kind:
                    continue
                key = media_kind, tmdb
                if key not in groups:
                    groups[key] = {**self._display_row(row, data), 'episodes':set()}
                if media_kind == 'tv':
                    groups[key]['episodes'].add((season, episode))
            return list(groups.values())
        for file in files:
            media_kind = file['kind']
            if kind is not None and media_kind != kind:
                continue
            tmdb = file.get('output_tmdb_id',file['tmdb_id'])
            season = file.get('output_season',file['season'])
            episode = file.get('output_episode',file['episode'])
            key = media_kind, tmdb
            if key not in groups:
                groups[key] = {**file, 'tmdb_id':tmdb, 'season':season, 'episode':episode, 'episodes':set()}
            if media_kind == "tv":
                groups[key]["episodes"].add((season, episode))
        return list(groups.values())

    def _media_rows(self, rows: list[dict], state: dict) -> list[dict]:
        items = {}
        for row in rows:
            identity = (row["kind"], row["tmdb_id"])
            if identity in items:
                continue
            metadata = self._metadata(row)
            title = metadata.get("title")
            if not title:
                path = PurePosixPath(row["path"])
                label = next((p for p in path.parts if "{tmdb-" in p), path.parent.name or path.stem)
                title = label.split("{tmdb-")[0].strip()
            parent = row["path"].rpartition("/")[0]
            category = row["category"] or "媒体"
            items[identity] = {
                "id": f"asset:{self.root_id}:{row['kind']}:{row['tmdb_id']}",

                "library_id": f"asset:{self.root_id}:{category}", "library_name": category,
                "tmdb_id": row["tmdb_id"], "title": title, "kind": row["kind"],
                "category": category, "poster_url": public_poster_url(metadata.get("poster_url")) or f"/api/v1/assets/{row['id']}/poster",
                "overview": metadata.get("overview") or None, "production_year": self._number(metadata.get("production_year")),
                "runtime_minutes": self._number(metadata.get("runtime_minutes")),
                "path": self.configured_path.rstrip("/") + "/" + parent if parent else self.configured_path,
                "synced_at": state["last_complete_at"], "source": "filesystem",
                "root_id": self.root_id, "asset_id": row["id"], "asset_version_id": row["version_id"],
            }
        return sorted(items.values(), key=lambda item: (item["title"].lower(), item["id"]))

    def library_options(self) -> list[dict]:
        groups: dict[str, dict] = {}
        for item in self.media():
            group = groups.setdefault(item["library_id"], {
                "library_id": item["library_id"], "library_name": item["library_name"], "item_count": 0})
            group["item_count"] += 1
        return list(groups.values())

    def media_item(self, item_id: str) -> dict | None:
        item = next((item for item in self.media() if item['id'] == item_id), None)
        if item is not None:
            return item
        prefix = f'asset:{self.root_id}:tv:'
        old_tmdb = item_id[len(prefix):] if item_id.startswith(prefix) else ''
        if len(old_tmdb) <= 19 and old_tmdb.isascii() and old_tmdb.isdigit() and 0 < int(old_tmdb) < 2**63 and projection_enabled(self.conn,int(old_tmdb)):
            return self.media_by_tmdb(int(old_tmdb),'tv')
        return None

    def media_by_tmdb(self, tmdb_id: int, kind: str | None = None) -> dict | None:
        with self.catalog.snapshot():
            state = self.require_current()
            items = self._media_rows(self._query_media(kind, tmdb_id), state)
            return items[0] if items else None

    def present_episodes(self, tmdb_id: int) -> set[tuple[int, int]]:
        with self.catalog.snapshot():
            self.require_current()
            rows = self._projected_files('tv',tmdb_id)
            return {(row['season'],row['episode']) for row in (rows if rows is not None else self._query_files('tv',tmdb_id))}

    def episodes_for_item(self, item: dict) -> list[dict]:
        with self.catalog.snapshot():
            self.require_current()
            tmdb_id = item['tmdb_id']
            projected = self._projected_files('tv',tmdb_id)
            rows: dict[tuple, dict] = {}
            for row in projected if projected is not None else self._query_files('tv',tmdb_id):
                key = (row['season'],row['episode'])
                rows.setdefault(key, {'season':key[0], 'episode':key[1], 'title':self._metadata(row).get('episode_title'),
                    'asset_id':row['id'], 'asset_version_id':row['version_id'],
                    'path':str(Path(self.configured_path) / row['path']), 'source':'filesystem'})
            return [rows[key] for key in sorted(rows)]

    def latest_episode(self, tmdb_id: int) -> dict | None:
        aired = sorted(key for key in self.aired_episodes(tmdb_id) if key[0] > 0)
        present = sorted(key for key in self.present_episodes(tmdb_id) if key[0] > 0)
        keys, source = (aired, "tmdb") if aired else (present, "filesystem")
        return {"season": keys[-1][0], "episode": keys[-1][1], "source": source} if keys else None

    def catalog_coordinates(self, tmdb_id: int | None = None) -> dict[tuple[int,int,int],tuple[int,int,int]]:
        return catalog_coordinates(self.conn,tmdb_id)

    def catalog_episode_cache(self, tmdb_ids: tuple[int,...]) -> list[dict]:
        return [{**dict(row),'aired':schedule_state(row['air_date']) == AirState.DUE} for row in self.conn.execute('''
            SELECT tmdb_id,season,episode,title,air_date FROM tmdb_episode_cache WHERE tmdb_id IN (SELECT value FROM json_each(?))
            ORDER BY tmdb_id,season,episode''', (json.dumps(tmdb_ids),))]

    def media_page(self, *, query: str | None = None, kind: str | None = None,
                   library_id: str | None = None, status: str | None = None,
                   cursor: str | None = None, limit: int = 50) -> dict:
        # The all-types control and existing clients use kind= for no filter.
        # Normalize before the identity query, which treats None as unrestricted.
        kind = kind or None
        with self.catalog.snapshot():
            state = self.require_current()
            files = self._query_media(kind)
            items = [item for item in self._media_rows(files, state) if (not query or query.strip().casefold() in item["title"].casefold())
                     and (not kind or item["kind"] == kind) and (not library_id or item["library_id"] == library_id)]
            present_by_id: dict[int, set] = {}
            aired_by_id: dict[int, set] = {}
            subscriptions_by_id: dict[tuple, list] = {}
            expected_by_id: dict[int,set[tuple[int,int]]] = {}
            coordinates = self.catalog_coordinates() if kind != 'movie' else {}
            works = {source[0]:output[0] for source,output in coordinates.items()}
            for row in files:
                if row["kind"] == "tv":
                    present_by_id[row["tmdb_id"]] = row["episodes"]
            for row in self.conn.execute("SELECT tmdb_id,season,episode,air_date FROM tmdb_episode_cache"):
                if schedule_state(row["air_date"]) == AirState.DUE:
                    aired_by_id.setdefault(row["tmdb_id"], set()).add((row["season"], row["episode"]))
            for row in self.conn.execute("SELECT * FROM subscription WHERE enabled=1 AND archived_at IS NULL"):
                tmdb = row['tmdb_id']
                subscriptions_by_id.setdefault((row['kind'],tmdb),[]).append(dict(row))
                if not coordinates or row['kind'] != 'tv':
                    continue
                primary = works.get(tmdb,tmdb)
                if primary != tmdb:
                    subscriptions_by_id.setdefault(('tv',primary),[]).append(dict(row))
                for season,episode in aired_by_id.get(tmdb,()):
                    if (row['season'] is None or row['season'] == season) and episode >= (row['start_episode'] or 1):
                        out_tmdb,out_season,out_episode = coordinates.get((tmdb,season,episode),(tmdb,season,episode))
                        expected_by_id.setdefault(out_tmdb,set()).add((out_season,out_episode))
            active: dict[tuple, int] = {}
            task_fields = 'tmdb_id,media_kind,state,episode_hold_reason' + (',season,episode' if coordinates else '')
            for row in self.conn.execute(f'SELECT {task_fields} FROM pipeline_task'):
                tmdb = row['tmdb_id']
                if coordinates and row['media_kind'] == 'tv':
                    tmdb = coordinates.get((tmdb,row['season'],row['episode']),(tmdb,0,0))[0]
                key = (row['media_kind'],tmdb)
                active[key] = active.get(key, 0) + int(row["state"] not in FINISHED_STATE_VALUES and not row["episode_hold_reason"])
            statuses = {row["tmdb_id"]: row["status"] for row in self.conn.execute("SELECT tmdb_id,status FROM tmdb_series_status")}
            for item in items:
                tmdb = item["tmdb_id"]
                present = present_by_id.get(tmdb, set()) if item["kind"] == "tv" else set()
                subscriptions = subscriptions_by_id.get((item["kind"], tmdb), [])
                expected = None
                if item['kind'] == 'tv' and subscriptions:
                    expected = expected_by_id.get(tmdb,set()) if coordinates else {
                        key for key in aired_by_id.get(tmdb, ()) if any(
                            (sub['season'] is None or sub['season'] == key[0])
                            and key[1] >= (sub['start_episode'] or 1) for sub in subscriptions)}
                airing = statuses.get(tmdb) if item["kind"] == "tv" else None
                aired = sorted(key for key in aired_by_id.get(tmdb, ()) if key[0] > 0)
                normal = sorted(key for key in present if key[0] > 0)
                latest = (aired or normal)[-1] if aired or normal else None
                item.update({"status": library_snapshot_status(item["kind"], present, expected, airing),
                    "presentEpisodeCount": len(present), "expectedEpisodeCount": len(expected or ()),
                    "expectedEpisodeCountKnown": bool(expected), "missingEpisodeCount": len((expected or set()) - present),
                    "activeTaskCount": active.get((item["kind"], tmdb), 0),
                    "subscriptionTracked": bool(subscriptions), "airingStatus": airing,
                    "latestEpisodeSeason": latest[0] if latest else None,
                    "latestEpisodeNumber": latest[1] if latest else None,
                    "latestEpisodeSource": ("tmdb" if aired else "filesystem") if latest else None})
            accepted = {"missing": "partial", "completed": "current_complete"}.get(status or "", status)
            items = [item for item in items if not accepted or item["status"] == accepted]
            total = len(items)
            title, identity = _media_cursor(cursor)
            if title is not None and identity:
                items = [item for item in items if (item["title"].lower(), item["id"]) > (title.lower(), identity)]
            size = max(1, min(limit, 100))
            page = items[:size]
            next_cursor = base64.urlsafe_b64encode(json.dumps({"title": page[-1]["title"], "id": page[-1]["id"]}).encode()).decode().rstrip("=") if len(items) > size else None
            # The SQLite snapshot has not changed. Recheck the external mount,
            # without recomputing the same generation's diagnostics twice.
            self._require_binding()
            age = (utcnow() - datetime.fromisoformat(state["last_complete_at"])).total_seconds()
            if not 0 <= age < 1800:
                raise InventoryUnavailable("inventory_not_current")
            return {"items": page, "total": total, "nextCursor": next_cursor,
                    "syncedAt": state["last_complete_at"], "inventory": {
                        "source": "filesystem", "rootId": self.root_id,
                        "scanId": state["published_scan_id"], "bindingVersion": self.binding_version,
                        "state": "current", "syncedAt": state["last_complete_at"],
                    }}

    def series_status_refresh_targets(self, max_age: timedelta) -> list[dict]:
        cutoff = iso(utcnow() - max_age)
        stale = {row["tmdb_id"] for row in self.conn.execute(
            "SELECT tmdb_id FROM tmdb_series_status WHERE fetched_at>=?", (cutoff,))}
        return [{"tmdbId": item["tmdb_id"], "title": item["title"]} for item in self.media()
                if item["kind"] == "tv" and item["tmdb_id"] not in stale]

    def scrape_targets(self) -> list[dict]:
        # Resolve each exact work directory, including multiple versions and categories.
        targets = {}
        for row in self._files():
            path = PurePosixPath(row["path"]).parent
            if row["kind"] == "tv" and path.name.lower().startswith("season "):
                path = path.parent
            key = (row["kind"], row["tmdb_id"], str(path))
            targets[key] = {"kind": key[0], "tmdbId": key[1], "dir": str(Path(self.configured_path) / path)}
        return list(targets.values())


class LibraryInventory:
    def __init__(self, conn: sqlite3.Connection, configuration: Callable[[], Any]):
        self.conn = conn
        self.configuration = configuration

    @property
    def local(self) -> bool:
        return True

    def reader(self) -> FilesystemLibrary:
        config = self.configuration()
        policy = inventory_config(getattr(config, "inventory", None))
        if not policy.get("rootId"):
            raise InventoryUnavailable("inventory_not_configured")
        return FilesystemLibrary(self.conn, policy["rootId"], policy["bindingVersion"], config.localMediaRoot)

    def require_current(self) -> None:
        if self.local:
            self.local_reader().require_current()

    def local_reader(self) -> FilesystemLibrary:
        reader = self.reader()
        if not isinstance(reader, FilesystemLibrary):
            raise InventoryUnavailable("inventory_source_not_local")
        return reader

    def status(self) -> dict:
        return self.local_reader().facts()

    def __getattr__(self, name: str):
        return getattr(self.reader(), name)


def _media_cursor(
    cursor: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    if not cursor:
        return None, None
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(
                cursor + "=" * (-len(cursor) % 4)
            ).decode()
        )
        return payload.get("title"), payload.get("id")
    except (ValueError, TypeError, json.JSONDecodeError):
        return None, None

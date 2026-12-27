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
from app.contracts.assets import InventoryBlockReason
from app.contracts.episodes import AirState, schedule_state
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.library import library_source
from app.services.filesystem_catalog.projection import ObservationProjection, project_observation
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore
from app.services.episode_identity.inventory_projection import catalog_coordinates, inventory_projection, previous_projection_ready, projection_enabled, projection_ready


_BLOCK_REASONS: dict[str, InventoryBlockReason] = {
    "inventory_not_configured": "not_configured",
    "inventory_source_not_local": "not_configured",
    "inventory_binding_unavailable": "binding_unavailable",
    "inventory_identity_unavailable": "scan_review",
    "identity_inventory_backfill_pending": "identity_backfill_pending",
}
_BLOCK_MESSAGES: dict[InventoryBlockReason, str] = {
    "not_configured": "请先登记并选用本地媒体目录",
    "binding_unavailable": "媒体目录挂载或绑定不可用，请核对原目录",
    "scan_required": "尚无完整的库存扫描，请先扫描媒体目录",
    "scan_in_progress": "正在扫描媒体目录，等待完整库存",
    "scan_stale": "库存扫描已过期，请重新扫描",
    "scan_review": "本地库存有问题项，请核对扫描结果",
    "scan_changed": "本地库存扫描或文件已变化，等待重新核对",
    "identity_backfill_pending": "正在核对当前库存的剧集编号，请稍后重试",
}


class InventoryUnavailable(ValueError):
    def __init__(self, code: str, *, reason: InventoryBlockReason | None = None,
                 root_id: str | None = None, last_complete_at: str | None = None):
        self.code = code
        self.reason = reason or _BLOCK_REASONS.get(code, "scan_changed")
        self.root_id = root_id
        self.last_complete_at = last_complete_at
        super().__init__(_BLOCK_MESSAGES[self.reason])

    def public_block(self) -> dict[str, str]:
        block: dict[str, str] = {"reason": self.reason}
        if self.root_id is not None:
            block["rootId"] = self.root_id
        if self.last_complete_at is not None:
            block["lastCompleteAt"] = self.last_complete_at
        return block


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
        except (CatalogStateError, CatalogReadError, OSError):
            raise InventoryUnavailable("inventory_binding_unavailable", root_id=self.root_id) from None
        try:
            self._require_binding()
        except InventoryUnavailable as exc:
            exc.last_complete_at = state["last_complete_at"]
            raise
        if state["inventory_state"] != "current" or state["health"] != "healthy":
            reason: InventoryBlockReason
            if (state["latest_scan"] or {}).get("status") in {"running", "staged"}:
                reason = "scan_in_progress"
            elif state["inventory_state"] == "initializing":
                reason = "scan_required"
            elif state["inventory_state"] == "stale":
                reason = "scan_stale"
            else:
                reason = "scan_review"
            raise InventoryUnavailable("inventory_not_current", reason=reason, root_id=self.root_id,
                                       last_complete_at=state["last_complete_at"])
        return state

    def _require_binding(self, root: dict | None = None) -> None:
        try:
            if root is None:
                root = CatalogStore(self.conn).root(self.root_id)
            if root["binding_version"] != self.binding_version or root["path"] != self.configured_path:
                raise InventoryUnavailable("inventory_not_current", reason="binding_unavailable", root_id=self.root_id)
            with RootReader(Path(root["path"])) as reader:
                verify_binding(reader, root)
        except (CatalogStateError, CatalogReadError, OSError):
            raise InventoryUnavailable("inventory_binding_unavailable", root_id=self.root_id) from None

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

    def _has_related_files(self, tmdb_id: int | None) -> bool:
        source = library_source(identity_filters=("kind",), related_tmdb_filter=tmdb_id is not None)
        return self.conn.execute(source + " SELECT 1 FROM verified LIMIT 1",
                                 {"kind": "tv", "tmdb_id": tmdb_id, "root": self.root_id}).fetchone() is not None

    def _projected_files(self, kind: str | None = None, tmdb_id: int | None = None,
                         *, all_request_coordinates: bool = False, last_complete_at: str | None = None,
                         display_scan: str | None = None) -> list[dict] | None:
        if kind == 'movie' or not projection_enabled(self.conn, None if all_request_coordinates else tmdb_id):
            return None
        ready = (previous_projection_ready(self.conn, self.root_id, display_scan) if display_scan is not None
                 else projection_ready(self.conn, self.root_id))
        if not ready:
            # An empty verified TV inventory cannot contain an alias under a different TMDB.
            if not self._has_related_files(tmdb_id):
                return self._query_files(kind, tmdb_id) if kind != "tv" else []
            raise InventoryUnavailable("identity_inventory_backfill_pending", root_id=self.root_id,
                                       last_complete_at=last_complete_at)
        values = {key: value for key, value in {'kind':kind, 'tmdb_id':tmdb_id}.items() if value is not None}
        where = ' AND '.join(f'{key}=:{key}' for key in values) or '1=1'
        source = library_source(identity_filters=('kind',) if kind else (),related_tmdb_filter=tmdb_id is not None) + inventory_projection(
            request_coordinates=all_request_coordinates or tmdb_id is not None, filter_tmdb=tmdb_id is not None, display_previous=display_scan is not None,
        )
        return [dict(row) for row in self.conn.execute(source + f'''SELECT * FROM inventory WHERE {where}
            ORDER BY native_tmdb_id!=output_tmdb_id,path,id''', {'root':self.root_id, 'display_scan':display_scan, **values})]

    def verified_media_snapshot(self, kind: str, tmdb_id: int) -> tuple[dict, list[dict]]:
        with self.catalog.snapshot():
            state = self.require_current()
            projected = self._projected_files(kind, tmdb_id, last_complete_at=state["last_complete_at"])
            return state, projected if projected is not None else self._query_files(kind, tmdb_id)

    def verified_episode_file(self, tmdb_id: int, episode_id: str) -> dict | None:
        """Read one matching file, including native aliases awaiting identity proof."""
        with self.catalog.snapshot():
            self.require_current()
            if not projection_enabled(self.conn, tmdb_id) or not projection_ready(self.conn, self.root_id):
                if not self._has_related_files(tmdb_id):
                    return None
                raise InventoryUnavailable("identity_inventory_backfill_pending", root_id=self.root_id)
            source = library_source(identity_filters=("kind",), related_tmdb_filter=True) + inventory_projection(
                request_coordinates=False, filter_tmdb=False)
            row = self.conn.execute(source + """
                SELECT i.episode_id,i.version_id,i.last_seen_scan_id FROM inventory i
                WHERE i.episode_id=:episode_id OR (i.tmdb_id,i.season,i.episode) IN (
                    SELECT tmdb_id,season,episode FROM episode_external_alias
                    WHERE episode_id=:episode_id AND state='active')
                ORDER BY (i.episode_id IS :episode_id) DESC,i.version_id LIMIT 1""",
                {"root": self.root_id, "kind": "tv", "tmdb_id": tmdb_id, "episode_id": episode_id}).fetchone()
            return dict(row) if row else None

    def require_snapshot(self, state: dict) -> dict:
        """Recheck the generation at a write boundary without scanning the library again."""
        try:
            root = CatalogStore(self.conn).root(self.root_id)
        except CatalogStateError:
            raise InventoryUnavailable("inventory_binding_unavailable", root_id=self.root_id) from None
        if (utcnow() >= datetime.fromisoformat(state["fresh_until"]) or any(
            root[key] != state[key] for key in ("published_scan_id", "binding_version", "change_seq", "health")
        )):
            raise InventoryUnavailable("inventory_not_current", root_id=self.root_id)
        self._require_binding(root)
        return root

    def presence_snapshot(self, poster_keys: set[tuple[str, int]]) -> tuple[dict, dict[tuple[str, int], set[tuple[int, int]]], dict[tuple[str, int], str]]:
        """Read presence and representative posters from one healthy generation."""
        with self.catalog.snapshot():
            state = self.require_current()
            presence, posters = self._read_presence(poster_keys, state)
            return state, presence, posters

    def _previous_display_generation(self) -> tuple[dict, str, str, str]:
        """Resolve the display-only generation inside the caller's read snapshot."""
        root = self.catalog.root(self.root_id, include_local_changes=False)
        self._require_binding()
        prior = root["published_scan_id"]
        if root["health"] == "healthy":
            self.require_current()  # binding, freshness, quarantine and visible observations
            proof = self.conn.execute("""SELECT d.verified_scan,d.verified_at,d.display_scan
                FROM inventory_display_evidence d WHERE root_id=? AND display_scan=? AND display_scan!=verified_scan
                  AND binding_version=? AND change_seq=?""",
                (self.root_id, prior, self.binding_version, root["change_seq"])).fetchone()
            if not proof or not previous_projection_ready(self.conn, self.root_id, prior):
                raise InventoryUnavailable("identity_inventory_backfill_pending", root_id=self.root_id)
            return root, prior, proof["verified_scan"], proof["verified_at"]
        active = root["latest_scan"] or {}
        unavailable = InventoryUnavailable("inventory_not_current", reason="scan_in_progress",
                                           root_id=self.root_id, last_complete_at=root["last_complete_at"])
        if (not prior or not root["last_complete_at"] or root["health"] != "incomplete"
                or root["reason"] != "scan_running" or active.get("status") not in {"running", "staged"}
                or root["quarantined_count"] or root["issue_count"] or root["counts"].get("missing_candidate")):
            raise unavailable
        # Staging is separate from published media_asset rows. A changed binding,
        # local write, expired lease or intervening failed scan invalidates display reuse.
        if not self.conn.execute("""
            SELECT 1 FROM asset_scan p JOIN asset_scan a ON a.root_id=p.root_id
            WHERE p.id=? AND p.root_id=? AND p.status='published' AND p.binding_version=?
              AND p.base_change_seq=? AND a.id=? AND a.lease_until>?
              AND a.binding_version=p.binding_version AND a.base_change_seq=p.base_change_seq
              AND NOT EXISTS (SELECT 1 FROM asset_scan other WHERE other.root_id=p.root_id
                  AND other.started_at>=p.finished_at AND other.id NOT IN (p.id,a.id))
              AND NOT EXISTS (SELECT 1 FROM media_asset m WHERE m.root_id=p.root_id
                  AND m.state='present' AND m.last_seen_scan_id IS NOT p.id)
        """, (prior, self.root_id, self.binding_version, root["change_seq"], active["id"], iso(utcnow()))).fetchone():
            raise unavailable
        if self.conn.execute("SELECT 1 FROM episode_inventory_backfill WHERE root_id=?", (self.root_id,)).fetchone() or projection_enabled(self.conn):
            if not self.conn.execute("""SELECT 1 FROM inventory_display_evidence WHERE root_id=?
                    AND verified_scan=? AND display_scan=? AND binding_version=? AND change_seq=?""",
                    (self.root_id, prior, prior, self.binding_version, root["change_seq"])).fetchone():
                raise InventoryUnavailable("identity_inventory_backfill_pending", root_id=self.root_id)
        return root, prior, prior, root["last_complete_at"]

    def previous_subscription_presence(self, keys: set[tuple[str, int]]) -> tuple[str, str, dict, dict]:
        """Last verified display facts only. Never a generation token usable for writes."""
        with self.catalog.snapshot():
            root, scan_id, verified, stamp = self._previous_display_generation()
            presence, posters = self._read_presence(keys, root, display_scan=scan_id)
            return verified, stamp, presence, posters

    def pending_media_display(self, item_id: str, blocked: InventoryUnavailable) -> dict | None:
        """A detail shell, resolved by the same library item and numbering as the healthy view."""
        prefix = f"asset:{self.root_id}:"
        if not item_id.startswith(prefix):
            return None
        kind, separator, raw = item_id[len(prefix):].partition(":")
        if not separator or kind not in {"tv", "movie"} or not raw.isascii() or not raw.isdigit() or len(raw) > 19:
            return None
        if not 0 < int(raw) < 2**63:
            return None
        with self.catalog.snapshot():
            # Without proof of the item's existence or canonical coordinates, do
            # not treat a request ID or subscription title as an inventory fact.
            result: dict[str, Any] = {"id": item_id, "kind": kind,
                "title": "剧集详情" if kind == "tv" else "电影详情",
                "inventoryState": "unavailable", "inventoryBlock": blocked.public_block()}
            try:
                root, scan_id, _, stamp = self._previous_display_generation()
                item = self._resolve_media_item(item_id, root, display_scan=scan_id)
                if item is None:
                    return None
                count = (len(self._present_episodes(item["tmdb_id"], display_scan=scan_id))
                         if item["kind"] == "tv" else 1)
            except InventoryUnavailable:
                return result
            # The canonical work, its source title, and distinct episode
            # coordinates must match the normal media detail reader. In
            # particular, an old alias URL is not the subscription namespace.
            if count == 0:
                return result
            result.update(id=item["id"], title=item["title"], inventoryState="previous", previousPresentCount=count)
            result["inventoryBlock"]["lastCompleteAt"] = stamp
            return result

    def _read_presence(self, poster_keys: set[tuple[str, int]], state: dict, *, display_scan: str | None = None):
        presence: dict[tuple[str, int], set[tuple[int, int]]] = {}
        representatives: dict[tuple, dict] = {}
        projected = self._projected_files(all_request_coordinates=True, last_complete_at=state["last_complete_at"],
                                          display_scan=display_scan)
        if projected is None:
            for row, data in self._presence_rows(poster_keys):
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
        return presence, posters

    def _presence_rows(self, identities: set[tuple[str, int]] | None = None) -> Iterator[tuple[sqlite3.Row, ObservationProjection]]:
        identity = """CASE WHEN json_valid(COALESCE(o.observation_json,v.observation_json))
            THEN json_extract(COALESCE(o.observation_json,v.observation_json),'$.identity.tmdb_id') END"""
        scope = f"""AND ({identity} IS NULL OR {identity} IN (SELECT value FROM json_each(:ids)))""" if identities is not None else ""
        rows = self.conn.execute(f"""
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
            WHERE a.root_id=:root AND a.state='present' {scope} ORDER BY a.path
        """, {"root": self.root_id, "ids": json.dumps(sorted({tmdb for _, tmdb in identities or ()}))})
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

    def _query_media(self, kind: str | None = None, tmdb_id: int | None = None,
                     *, display_scan: str | None = None) -> list[dict]:
        groups: dict[tuple, dict] = {}
        files = self._projected_files(kind, tmdb_id, display_scan=display_scan)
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

    def _display_title(self, row: dict, metadata: dict | None = None) -> str:
        if metadata is not None:
            title = metadata.get('title')
        elif row.get('display_fields') is not None:
            title = next((value for key, value in row['display_fields'] if key == 'title'), None)
        else:
            title = self._metadata(row).get('title')
        if title:
            return str(title)
        path = PurePosixPath(row['path'])
        label = next((p for p in path.parts if '{tmdb-' in p), path.parent.name or path.stem)
        return label.split('{tmdb-')[0].strip()

    def _media_rows(self, rows: list[dict], state: dict) -> list[dict]:
        items = {}
        for row in rows:
            identity = (row["kind"], row["tmdb_id"])
            if identity in items:
                continue
            metadata = self._metadata(row)
            title = self._display_title(row, metadata)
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
        with self.catalog.snapshot():
            self.require_current()
            rows = sorted(self._query_media(), key=lambda row: self._display_title(row).lower())
            groups: dict[str, dict] = {}
            for row in rows:
                category = row['category'] or '媒体'
                group = groups.setdefault(category, {"library_id": f"asset:{self.root_id}:{category}",
                    "library_name": category, "item_count": 0})
                group['item_count'] += 1
            return list(groups.values())

    def media_item(self, item_id: str) -> dict | None:
        with self.catalog.snapshot():
            state = self.require_current()
            return self._resolve_media_item(item_id, state)

    def _resolve_media_item(self, item_id: str, state: dict, *, display_scan: str | None = None) -> dict | None:
        for row in self._query_media(display_scan=display_scan):
            if f"asset:{self.root_id}:{row['kind']}:{row['tmdb_id']}" == item_id:
                return self._media_rows([row], state)[0]
        prefix = f'asset:{self.root_id}:tv:'
        old_tmdb = item_id[len(prefix):] if item_id.startswith(prefix) else ''
        if len(old_tmdb) <= 19 and old_tmdb.isascii() and old_tmdb.isdigit() and 0 < int(old_tmdb) < 2**63 and projection_enabled(self.conn, int(old_tmdb)):
            items = self._media_rows(self._query_media('tv', int(old_tmdb), display_scan=display_scan), state)
            return items[0] if items else None
        return None

    def media_by_tmdb(self, tmdb_id: int, kind: str | None = None) -> dict | None:
        with self.catalog.snapshot():
            state = self.require_current()
            items = self._media_rows(self._query_media(kind, tmdb_id), state)
            return items[0] if items else None

    def present_episodes(self, tmdb_id: int) -> set[tuple[int, int]]:
        with self.catalog.snapshot():
            self.require_current()
            return self._present_episodes(tmdb_id)

    def _present_episodes(self, tmdb_id: int, *, display_scan: str | None = None) -> set[tuple[int, int]]:
        rows = self._projected_files('tv', tmdb_id, display_scan=display_scan)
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

    def _identity_rows(self, sql: str, identities: list[int], *, has_where: bool = False):
        for offset in range(0, len(identities), 400):
            chunk = identities[offset:offset + 400]
            yield from self.conn.execute(sql + (" AND " if has_where else " WHERE ")
                                         + "tmdb_id IN (" + ",".join("?" for _ in chunk) + ")", chunk)

    def _enrich_media(self, items: list[dict], files: list[dict]) -> None:
        identities = list({item["tmdb_id"] for item in items})
        tv_ids = list({item["tmdb_id"] for item in items if item["kind"] == "tv"})
        present_by_id: dict[int, set] = {}
        aired_by_id: dict[int, set] = {}
        subscriptions_by_id: dict[tuple, list] = {}
        for row in files:
            if row["kind"] == "tv":
                present_by_id[row["tmdb_id"]] = row["episodes"]
        coordinates = self.catalog_coordinates() if tv_ids else {}
        related = {source[0] for source, target in coordinates.items() if target[0] in tv_ids}
        tv_ids = sorted(set(tv_ids) | related)
        identities = sorted(set(identities) | related)
        primary_by_tmdb = {source[0]: target[0] for source, target in coordinates.items()}
        for row in self._identity_rows("SELECT tmdb_id,season,episode,air_date FROM tmdb_episode_cache", tv_ids):
            if schedule_state(row["air_date"]) == AirState.DUE:
                aired_by_id.setdefault(row["tmdb_id"], set()).add((row["season"], row["episode"]))
        for row in self._identity_rows("SELECT * FROM subscription WHERE enabled=1 AND archived_at IS NULL", identities, has_where=True):
            subscriptions_by_id.setdefault((row["kind"], row["tmdb_id"]), []).append(dict(row))
            primary = primary_by_tmdb.get(row["tmdb_id"])
            if row["kind"] == "tv" and primary is not None and primary != row["tmdb_id"]:
                subscriptions_by_id.setdefault(("tv", primary), []).append(dict(row))
        active: dict[tuple, int] = {}
        finished = tuple(FINISHED_STATE_VALUES)
        for offset in range(0, len(identities), 400):
            chunk = identities[offset:offset + 400]
            fields = "tmdb_id,media_kind,season,episode" if coordinates else "tmdb_id,media_kind"
            rows = self.conn.execute(f"SELECT {fields},COUNT(*) AS count FROM pipeline_task WHERE tmdb_id IN ("
                + ",".join("?" for _ in chunk) + ") AND state NOT IN (" + ",".join("?" for _ in finished)
                + f") AND COALESCE(episode_hold_reason,'')='' GROUP BY {fields}", (*chunk, *finished))
            for row in rows:
                target = row["tmdb_id"]
                if coordinates and row["media_kind"] == "tv":
                    source = (target, row["season"], row["episode"])
                    target = coordinates.get(source, source)[0]
                key = row["media_kind"], target
                active[key] = active.get(key, 0) + row["count"]
        statuses = {row["tmdb_id"]: row["status"] for row in self._identity_rows("SELECT tmdb_id,status FROM tmdb_series_status", tv_ids)}
        for item in items:
            tmdb = item["tmdb_id"]
            present = present_by_id.get(tmdb, set()) if item["kind"] == "tv" else set()
            subscriptions = subscriptions_by_id.get((item["kind"], tmdb), [])
            expected = None
            if item["kind"] == "tv" and subscriptions:
                expected = set()
                for sub in subscriptions:
                    source_tmdb = sub["tmdb_id"]
                    for season, episode in aired_by_id.get(source_tmdb, ()):
                        if (season <= 0 if sub["season"] is None else season != sub["season"]) or episode < (sub["start_episode"] or 1):
                            continue
                        source = (source_tmdb, season, episode)
                        target_tmdb, target_season, target_episode = coordinates.get(source, source)
                        if target_tmdb == tmdb:
                            expected.add((target_season, target_episode))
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

    def media_count(self) -> int:
        with self.catalog.snapshot():
            self.require_current()
            return len(self._query_media())

    async def media_page_async(self, **filters) -> dict:
        from app.file_work import read_snapshot
        return await read_snapshot(self.conn, lambda own: FilesystemLibrary(
            own, self.root_id, self.binding_version, self.configured_path).media_page(**filters))
    def catalog_coordinates(self, tmdb_id: int | None = None) -> dict[tuple[int,int,int],tuple[int,int,int]]:
        return catalog_coordinates(self.conn,tmdb_id)

    def catalog_episode_cache(self, tmdb_ids: tuple[int,...]) -> list[dict]:
        return [{**dict(row),'aired':schedule_state(row['air_date']) == AirState.DUE} for row in self.conn.execute('''
            SELECT tmdb_id,season,episode,title,air_date FROM tmdb_episode_cache WHERE tmdb_id IN (SELECT value FROM json_each(?))
            ORDER BY tmdb_id,season,episode''', (json.dumps(tmdb_ids),))]

    def media_page(self, *, query: str | None = None, kind: str | None = None,
                   library_id: str | None = None, status: str | None = None,
                   cursor: str | None = None, limit: int = 50) -> dict:
        title, identity = _media_cursor(cursor)
        kind = kind or None
        size = max(1, min(limit, 100))
        with self.catalog.snapshot():
            state = self.require_current()
            # Global verified facts still authorize the inventory. Build only a
            # cheap work index here; posters, cards and live state belong to the
            # requested page. Immutable observation decoding is already bounded
            # and memoized by content, without caching inventory authority.
            indexed = []
            term = (query or '').strip().casefold()
            for row in self._query_media(kind):
                display = self._display_title(row)
                category_id = f"asset:{self.root_id}:{row['category'] or '媒体'}"
                if (term and term not in display.casefold()) or (library_id and library_id != category_id):
                    continue
                key = display.lower(), f"asset:{self.root_id}:{row['kind']}:{row['tmdb_id']}"
                indexed.append((key, row))
            indexed.sort(key=lambda entry: entry[0])
            total = len(indexed)
            if not status:
                if title is not None and identity:
                    indexed = [entry for entry in indexed if entry[0] > (title.lower(), identity)]
                indexed = indexed[:size + 1]
            files = [row for _, row in indexed]
            items = self._media_rows(files, state)
            self._enrich_media(items, files)
            # State filters require the live candidate projection before paging.
            if status:
                accepted = {"missing": "partial", "completed": "current_complete"}.get(status, status)
                items = [item for item in items if item['status'] == accepted]
                total = len(items)
                if title is not None and identity:
                    items = [item for item in items
                             if (item['title'].lower(), item['id']) > (title.lower(), identity)]
            page = items[:size]
            next_cursor = None
            if len(items) > size:
                marker = {"title": page[-1]['title'], "id": page[-1]['id']}
                next_cursor = base64.urlsafe_b64encode(json.dumps(marker).encode()).decode().rstrip('=')
            self._require_binding()
            age = (utcnow() - datetime.fromisoformat(state['last_complete_at'])).total_seconds()
            if not 0 <= age < 1800:
                raise InventoryUnavailable("inventory_not_current")
            return {"items": page, "total": total, "nextCursor": next_cursor,
                    "syncedAt": state['last_complete_at'], "inventory": {
                        "source": "filesystem", "rootId": self.root_id,
                        "scanId": state['published_scan_id'], "bindingVersion": self.binding_version,
                        "state": "current", "syncedAt": state['last_complete_at'],
                    }}

    def series_status_refresh_targets(self, max_age: timedelta) -> list[dict]:
        cutoff = iso(utcnow() - max_age)
        stale = {row["tmdb_id"] for row in self.conn.execute(
            "SELECT tmdb_id FROM tmdb_series_status WHERE fetched_at>=?", (cutoff,))}
        return [{"tmdbId": item["tmdb_id"], "title": item["title"]} for item in self.media()
                if item["kind"] == "tv" and item["tmdb_id"] not in stale]

    async def scrape_targets_async(self) -> list[dict]:
        from app.file_work import read_snapshot
        return await read_snapshot(self.conn, lambda own: FilesystemLibrary(
            own, self.root_id, self.binding_version, self.configured_path,
        ).scrape_targets())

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
        if len(cursor) > 4096:
            raise ValueError("invalid_media_cursor")
        payload = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b'-_', validate=True).decode())
        if (not isinstance(payload, dict) or set(payload) != {"title", "id"}
                or not isinstance(payload["title"], str) or len(payload["title"]) > 2048
                or not isinstance(payload["id"], str) or not payload["id"] or len(payload["id"]) > 512):
            raise ValueError("invalid_media_cursor")
        return payload["title"], payload["id"]
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("invalid_media_cursor") from exc

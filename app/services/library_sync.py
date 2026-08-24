import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.pipeline_store import SnapshotStore
from app.services.emby import EmbyClient


logger = logging.getLogger("library.sync")


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EmbyLibrarySyncService:
    """Builds the local read-only Emby snapshot used by every product page."""

    def __init__(self, server_repo: Any, snapshots: SnapshotStore):
        self.server_repo = server_repo
        self.snapshots = snapshots
        self._sync_lock = asyncio.Lock()
        self._last_sync_monotonic = 0.0
        self._last_sync_result: Optional[Dict[str, Any]] = None

    def client_for(self, server: Dict[str, Any]) -> EmbyClient:
        return EmbyClient(
            server["id"], server["name"], server["url"], server.get("api_key")
        )

    async def sync_all(self, *, force: bool = False) -> Dict[str, Any]:
        """Coalesce task confirmation polls into at most one sync per 45 seconds."""
        async with self._sync_lock:
            if (
                not force
                and self._last_sync_result is not None
                and time.monotonic() - self._last_sync_monotonic < 45
            ):
                return self._last_sync_result
            results = []
            for server in self.server_repo.fetch_all():
                try:
                    results.append(await self.sync_server(server))
                except Exception as exc:
                    logger.exception("Emby snapshot sync failed for %s", server.get("name"))
                    results.append({"serverId": server["id"], "ok": False, "error": str(exc)})
            result = {
                "ok": bool(results) and all(item["ok"] for item in results),
                "servers": results,
                "syncedAt": utc_iso(),
            }
            self._last_sync_monotonic = time.monotonic()
            self._last_sync_result = result
            return result

    async def sync_server(self, server: Dict[str, Any]) -> Dict[str, Any]:
        client = self.client_for(server)
        libraries = await client.libraries()
        media_rows: List[Dict[str, Any]] = []
        episode_rows: List[Dict[str, Any]] = []
        synced_at = utc_iso()

        for library in libraries:
            items = await client.items(library.id)
            for item in items:
                kind = "tv" if item.kind.lower() == "series" else "movie"
                category = self._category(library.name, kind)
                media_rows.append({
                    "server_id": server["id"],
                    "library_id": library.id,
                    "library_name": library.name,
                    "emby_item_id": item.id,
                    "tmdb_id": item.tmdb_id,
                    "title": item.name,
                    "kind": kind,
                    "category": category,
                    "poster_url": f"/api/v1/library/poster/{server['id']}/{item.id}",
                    "overview": item.overview,
                    "production_year": item.production_year,
                    "runtime_minutes": item.run_time_minutes,
                    "path": item.path,
                    "synced_at": synced_at,
                })
                if kind != "tv":
                    continue
                for season in await client.series_seasons(item.id):
                    try:
                        season_number = int(season.sort_meta.get("IndexNumber", "0"))
                    except ValueError:
                        continue
                    if season_number <= 0:
                        continue
                    for episode in await client.episodes(season.id):
                        try:
                            episode_number = int(episode.sort_meta.get("IndexNumber", "0"))
                        except ValueError:
                            continue
                        if episode_number <= 0:
                            continue
                        episode_rows.append({
                            "server_id": server["id"],
                            "library_id": library.id,
                            "series_item_id": item.id,
                            "season_item_id": season.id,
                            "emby_item_id": episode.id,
                            "tmdb_id": item.tmdb_id,
                            "season": season_number,
                            "episode": episode_number,
                            "title": episode.name,
                            "path": episode.path,
                            "synced_at": synced_at,
                        })

        self.snapshots.replace_emby_snapshot(server["id"], media_rows, episode_rows)
        self._ensure_default_mappings(server["id"], libraries)
        return {
            "serverId": server["id"],
            "serverName": server["name"],
            "ok": True,
            "mediaCount": len(media_rows),
            "episodeCount": len(episode_rows),
        }

    async def refresh(
        self, server_id: str, library_id: Optional[str] = None, **options: Any
    ) -> None:
        await self.client_for(self._server(server_id)).refresh(library_id, **options)

    async def season_episodes(self, server_id: str, season_item_id: str) -> List[Any]:
        """List one season's episodes straight from Emby, snapshot bypassed.

        The snapshot deliberately drops episodes Emby imported without a
        number, so a caller that needs to *see* those has to ask Emby itself.
        """
        return await self.client_for(self._server(server_id)).episodes(season_item_id)

    def _server(self, server_id: str) -> Dict[str, Any]:
        server = next(
            (item for item in self.server_repo.fetch_all() if item["id"] == server_id), None
        )
        if not server:
            raise KeyError(server_id)
        return server

    @staticmethod
    def _category(library_name: str, kind: str) -> str:
        for category in ("电影", "剧集", "动漫", "综艺"):
            if category in library_name:
                return category
        return "电影" if kind == "movie" else "剧集"

    def _ensure_default_mappings(self, server_id: str, libraries: List[Any]) -> None:
        existing = {item["category"] for item in self.snapshots.mappings(server_id)}
        by_name = {library.name: library for library in libraries}
        for category in ("电影", "剧集", "动漫", "综艺"):
            if category in existing:
                continue
            library = by_name.get(category)
            if library:
                self.snapshots.upsert_mapping({
                    "server_id": server_id,
                    "category": category,
                    "library_id": library.id,
                    "library_name": library.name,
                    "local_root": "/media",
                })

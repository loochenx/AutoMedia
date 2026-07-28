import httpx
import logging
from typing import List, Dict, Any, Optional

logger = logging.getLogger("emby")

class MediaUser:
    def __init__(self, id: str, name: str, is_admin: bool):
        self.id = id
        self.name = name
        self.is_admin = is_admin

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "isAdmin": self.is_admin
        }

class MediaLibrary:
    def __init__(self, id: str, name: str, kind: str):
        self.id = id
        self.name = name
        self.kind = kind

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind
        }

class MediaItem:
    def __init__(self, id: str, name: str, kind: str, library_id: str,
                 tags: Optional[List[str]] = None, sort_meta: Optional[Dict[str, str]] = None,
                 provider_ids: Optional[Dict[str, str]] = None, overview: Optional[str] = None,
                 production_year: Optional[int] = None, run_time_minutes: Optional[int] = None):
        self.id = id
        self.name = name
        self.kind = kind
        self.library_id = library_id
        self.tags = list(tags) if tags else []
        self.sort_meta = sort_meta or {}
        self.provider_ids = provider_ids or {}
        self.overview = overview
        self.production_year = production_year
        self.run_time_minutes = run_time_minutes

    @property
    def tmdb_id(self) -> Optional[int]:
        val = self.provider_ids.get("Tmdb") or self.provider_ids.get("tmdb")
        if val:
            try:
                return int(val)
            except ValueError:
                pass
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "libraryId": self.library_id,
            "tags": self.tags,
            "sortMeta": self.sort_meta,
            "providerIds": self.provider_ids,
            "overview": self.overview,
            "productionYear": self.production_year,
            "runTimeMinutes": self.run_time_minutes
        }

class EmbyClient:
    def __init__(self, instance_id: str, name: str, url: str, api_key: Optional[str] = None, proxy: Optional[str] = None):
        self.instance_id = instance_id
        self.name = name
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.proxy = proxy

    def _headers(self) -> Dict[str, str]:
        headers = {}
        if self.api_key:
            headers["X-Emby-Token"] = self.api_key
        return headers

    def _httpx_client(self) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
        if self.proxy and self.proxy.strip():
            return httpx.AsyncClient(proxy=self.proxy.strip(), limits=limits, timeout=10.0)
        return httpx.AsyncClient(limits=limits, timeout=10.0)

    async def ping(self) -> bool:
        try:
            async with self._httpx_client() as client:
                resp = await client.get(
                    f"{self.url}/System/Info/Public",
                    headers=self._headers()
                )
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"Emby ping failed for {self.name}: {e}")
            return False

    async def users(self) -> List[MediaUser]:
        async with self._httpx_client() as client:
            resp = await client.get(
                f"{self.url}/Users",
                headers=self._headers()
            )
            resp.raise_for_status()
            users = []
            for row in resp.json():
                policy = row.get("Policy") or {}
                users.append(MediaUser(
                    id=row["Id"],
                    name=row["Name"],
                    is_admin=policy.get("IsAdministrator", False)
                ))
            return users

    async def libraries(self) -> List[MediaLibrary]:
        async with self._httpx_client() as client:
            resp = await client.get(
                f"{self.url}/Library/VirtualFolders",
                headers=self._headers()
            )
            resp.raise_for_status()
            libs = []
            for row in resp.json():
                libs.append(MediaLibrary(
                    id=row["ItemId"],
                    name=row["Name"],
                    kind=row.get("CollectionType", "")
                ))
            return libs

    async def refresh(self, library_id: Optional[str] = None):
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        async with self._httpx_client() as client:
            endpoint = f"{self.url}/Items/{library_id}/Refresh" if library_id else f"{self.url}/Library/Refresh"
            resp = await client.post(
                endpoint,
                headers=headers
            )
            resp.raise_for_status()

    async def image(self, item_id: str) -> tuple[bytes, str]:
        async with self._httpx_client() as client:
            response = await client.get(
                f"{self.url}/Items/{item_id}/Images/Primary",
                params={"maxHeight": "600", "maxWidth": "420"},
                headers=self._headers(),
            )
            response.raise_for_status()
        return response.content, response.headers.get("content-type", "image/jpeg")

    async def items(self, library_id: str) -> List[MediaItem]:
        params = {
            "ParentId": library_id,
            "Recursive": "true",
            "IncludeItemTypes": "Series,Movie",
            "Fields": "ProviderIds,Overview,ProductionYear,RunTimeMinutes",
            "Limit": "500"
        }
        async with self._httpx_client() as client:
            items = []
            start = 0
            while True:
                params["StartIndex"] = str(start)
                resp = await client.get(f"{self.url}/Items", params=params, headers=self._headers())
                resp.raise_for_status()
                payload = resp.json()
                rows = payload.get("Items", []) or []
                for row in rows:
                    items.append(MediaItem(
                        id=row["Id"], name=row["Name"], kind=row.get("Type", ""),
                        library_id=library_id, provider_ids=row.get("ProviderIds") or {},
                        overview=row.get("Overview"), production_year=row.get("ProductionYear"),
                        run_time_minutes=row.get("RunTimeMinutes")
                    ))
                start += len(rows)
                if not rows or start >= int(payload.get("TotalRecordCount") or start):
                    break
            return items

    async def series_seasons(self, series_id: str) -> List[MediaItem]:
        params = {
            "ParentId": series_id,
            "IncludeItemTypes": "Season",
            "Fields": "IndexNumber,Overview,ProductionYear"
        }
        async with self._httpx_client() as client:
            resp = await client.get(
                f"{self.url}/Items",
                params=params,
                headers=self._headers()
            )
            resp.raise_for_status()
            items = []
            for row in resp.json().get("Items", []) or []:
                idx = row.get("IndexNumber")
                sort_meta = {"IndexNumber": str(idx)} if idx is not None else {}
                items.append(MediaItem(
                    id=row["Id"],
                    name=row["Name"],
                    kind=row.get("Type", ""),
                    library_id=series_id,
                    sort_meta=sort_meta,
                    overview=row.get("Overview"),
                    production_year=row.get("ProductionYear")
                ))
            return items

    async def episodes(self, season_id: str) -> List[MediaItem]:
        params = {
            "ParentId": season_id,
            "IncludeItemTypes": "Episode",
            "Fields": "IndexNumber,Overview,RunTimeMinutes"
        }
        async with self._httpx_client() as client:
            resp = await client.get(
                f"{self.url}/Items",
                params=params,
                headers=self._headers()
            )
            resp.raise_for_status()
            items = []
            for row in resp.json().get("Items", []) or []:
                idx = row.get("IndexNumber")
                sort_meta = {"IndexNumber": str(idx)} if idx is not None else {}
                items.append(MediaItem(
                    id=row["Id"],
                    name=row["Name"],
                    kind=row.get("Type", ""),
                    library_id=season_id,
                    sort_meta=sort_meta,
                    overview=row.get("Overview"),
                    run_time_minutes=row.get("RunTimeMinutes")
                ))
            return items

    def poster_url(self, item_id: str) -> str:
        url = f"{self.url}/Items/{item_id}/Images/Primary?maxHeight=400&maxWidth=280"
        if self.api_key:
            url += f"&api_key={self.api_key}"
        return url

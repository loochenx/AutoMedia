"""Read-only Drivemby adapter for the currently bound single NAS.

This module has no inventory repository, refresh, transfer or task-state
dependencies. A failed/partial read cannot become an empty production library.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


USER_AGENT = "AutoMedia-Drivemby/1.0"
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")


class DrivembyError(RuntimeError):
    """Only safe codes leave the HTTP boundary; never include URLs or bodies."""

    def __init__(self, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise DrivembyError("invalid_identifier")
    return quote(value, safe="")


def number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    if (delay := number(value)) is not None:
        return delay
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0, ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))


def relative_path(value: Any) -> str:
    if (
        not isinstance(value, str) or not value or value.startswith("/")
        or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise DrivembyError("invalid_source_path")
    return value


@dataclass(frozen=True)
class CatalogFile:
    item_id: str
    source_id: str
    tmdb_id: int
    kind: str
    season: int
    episode: int
    episode_end: int
    ref: str
    size: int | None


class DrivembyClient:
    """Only documented catalog reads and explicitly selected PlaybackInfo.

    No automatic login retries or account mutations. Callers retain pending
    work and use retry_after for a later poll rather than retrying 115 writes.
    """

    def __init__(self, server_url: str = "https://drivemby.com", *,
                 transport: httpx.AsyncBaseTransport | None = None, page_size: int = 200):
        try:
            parts = urlsplit(server_url)
            valid = (parts.scheme == "https" and parts.hostname == "drivemby.com"
                     and parts.port in (None, 443) and not parts.username and not parts.password
                     and not parts.query and not parts.fragment and parts.path in ("", "/", "/emby", "/emby/"))
        except ValueError:
            valid = False
        if not valid or not 1 <= page_size <= 200:
            raise DrivembyError("invalid_official_server_or_page_size")
        self.base = server_url.rstrip("/")
        self.page_size = page_size
        self.token = ""
        self.user_id = ""
        self.request_count = 0
        self.http = httpx.AsyncClient(timeout=20, follow_redirects=False, transport=transport)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def close(self) -> None:
        self.token = self.user_id = ""
        await self.http.aclose()

    async def _request(self, path: str, params: dict | None = None, *, login: dict | None = None) -> dict:
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
                   "X-Emby-Authorization": 'MediaBrowser Client="AutoMedia", Device="NAS", DeviceId="automedia-drivemby", Version="1"'}
        if login is None:
            if not self.token or not self.user_id:
                raise DrivembyError("authentication_required")
            headers["X-Emby-Token"] = self.token
        elif path != "/Users/AuthenticateByName":
            raise DrivembyError("write_forbidden")
        try:
            self.request_count += 1
            async with self.http.stream("POST" if login is not None else "GET", self.base + path,
                                        params=params, headers=headers, json=login) as response:
                if response.status_code != 200:
                    retry = _retry_after_seconds(response.headers.get("Retry-After"))
                    raise DrivembyError(f"http_{response.status_code}", retry)
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 16 * 1024 * 1024:
                        raise DrivembyError("response_too_large")
                data = json.loads(chunks)
        except httpx.HTTPError:
            raise DrivembyError("network_unavailable") from None
        except (ValueError, UnicodeError):
            raise DrivembyError("invalid_json") from None
        if not isinstance(data, dict):
            raise DrivembyError("invalid_response_object")
        return data

    async def authenticate(self, username: str, password: str) -> None:
        self.token = self.user_id = ""
        if not username or not password:
            raise DrivembyError("connection_credentials_missing")
        data = await self._request("/Users/AuthenticateByName", login={"Username": username, "Pw": password})
        user = data.get("User")
        token = data.get("AccessToken")
        if not isinstance(user, dict) or not isinstance(token, str) or not token:
            raise DrivembyError("invalid_authentication_response")
        identifier(user.get("Id"))
        self.user_id, self.token = user["Id"], token

    async def _pages(self, path: str, params: dict | None = None) -> list[dict]:
        rows: list[dict] = []
        seen: set[str] = set()
        total: int | None = None
        for _ in range(100):
            data = await self._request(path, dict(params or {}, StartIndex=len(rows), Limit=self.page_size))
            batch, count = data.get("Items"), number(data.get("TotalRecordCount"))
            if not isinstance(batch, list) or count is None or count < 0:
                raise DrivembyError("pagination_contract_missing")
            if total is not None and total != count:
                raise DrivembyError("pagination_changed")
            total = count
            if len(batch) > self.page_size or (not batch and len(rows) < total):
                raise DrivembyError("pagination_incomplete")
            for row in batch:
                if not isinstance(row, dict):
                    raise DrivembyError("invalid_catalog_item")
                key = identifier(row.get("Id"))
                if key in seen:
                    raise DrivembyError("pagination_duplicate")
                seen.add(key)
            rows.extend(batch)
            if len(rows) == total:
                return rows
            if len(rows) > total:
                raise DrivembyError("pagination_overflow")
        raise DrivembyError("pagination_budget_exceeded")

    async def catalog(self, tmdb_id: int, kind: str) -> list[CatalogFile]:
        if kind not in ("movie", "tv") or tmdb_id <= 0:
            raise DrivembyError("invalid_work_identity")
        user = identifier(self.user_id)
        parents = await self._pages(f"/Users/{user}/Items", {
            "Recursive": "true", "IncludeItemTypes": "Movie" if kind == "movie" else "Series",
            "AnyProviderIdEquals": f"Tmdb.{tmdb_id}", "GroupItemsIntoCollections": "false",
        })
        result: list[CatalogFile] = []
        for parent in parents:
            providers = parent.get("ProviderIds") or {}
            if (not isinstance(providers, dict)
                or number(providers.get("Tmdb") or providers.get("tmdb")) != tmdb_id
                or parent.get("Type") != ("Movie" if kind == "movie" else "Series")):
                raise DrivembyError("work_identity_mismatch")
            items = [parent] if kind == "movie" else await self._pages(
                f"/Shows/{identifier(parent['Id'])}/Episodes", {"UserId": self.user_id})
            for row in items:
                item_id = identifier(row.get("Id"))
                # Episodes already include full origins on the current API. Avoid
                # hundreds of detail requests for a long season; incomplete list
                # entries still require detail and fail closed if it is missing.
                complete_episode = (kind == "tv" and row.get("SeriesId") == parent["Id"]
                                    and isinstance(row.get("MediaSources"), list) and row["MediaSources"])
                item = row if complete_episode else await self._request(f"/Users/{user}/Items/{item_id}")
                if item.get("Id") != row["Id"] or item.get("Type") != ("Movie" if kind == "movie" else "Episode"):
                    raise DrivembyError("item_identity_mismatch")
                if kind == "tv":
                    if item.get("SeriesId") != parent["Id"]:
                        raise DrivembyError("series_identity_mismatch")
                    season, episode = number(item.get("ParentIndexNumber")), number(item.get("IndexNumber"))
                    end = number(item.get("IndexNumberEnd")) if item.get("IndexNumberEnd") is not None else episode
                    if season is None or episode is None or end is None or season < 0 or episode <= 0 or end < episode or end - episode > 100:
                        raise DrivembyError("episode_identity_missing")
                else:
                    season = episode = end = 0
                    ids = item.get("ProviderIds") or {}
                    if not isinstance(ids, dict) or number(ids.get("Tmdb") or ids.get("tmdb")) != tmdb_id:
                        raise DrivembyError("work_identity_mismatch")
                sources = item.get("MediaSources")
                if not isinstance(sources, list) or not sources:
                    raise DrivembyError("file_sources_missing")
                for source in sources:
                    if not isinstance(source, dict) or not isinstance(source.get("Origin"), dict):
                        raise DrivembyError("file_origin_missing")
                    origin = source["Origin"]
                    if str(origin.get("Drive") or "").lower() != "nas":
                        continue
                    filename = relative_path(origin.get("FileName"))
                    if "/" in filename:
                        raise DrivembyError("invalid_source_path")
                    directory = origin.get("Directory")
                    if not isinstance(directory, str):
                        raise DrivembyError("file_origin_missing")
                    ref = relative_path(directory.strip("/") + "/" + filename if directory.strip("/") else filename)
                    if not filename.lower().endswith(".strm"):
                        continue
                    identifier(source.get("Id"))
                    result.append(CatalogFile(item["Id"], source["Id"], tmdb_id, kind,
                                              season, episode, end, ref, number(source.get("Size"))))
        return result

    async def playback_source(self, item_id: str, source_id: str) -> dict:
        identifier(source_id)
        data = await self._request(f"/Items/{identifier(item_id)}/PlaybackInfo", {
            "UserId": self.user_id, "MediaSourceId": source_id, "PlaybackUserAgent": USER_AGENT,
        })
        sources = data.get("MediaSources")
        if not isinstance(sources, list):
            raise DrivembyError("selected_source_missing")
        chosen = [s for s in sources if isinstance(s, dict) and s.get("Id") == source_id]
        if len(chosen) != 1:
            raise DrivembyError("selected_source_ambiguous")
        return chosen[0]

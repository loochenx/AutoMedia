import ipaddress
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx


logger = logging.getLogger("pansou")


class PansouSearchError(RuntimeError):
    """PanSou is unavailable or rejected the request."""

    def __init__(
        self, message: str, status_code: Optional[int] = None,
        retry_after: Optional[int] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass
class ResourceHit:
    title: str
    link: str
    source: str = "盘搜"
    published_at: Optional[str] = None
    work_title: Optional[str] = None
    password: Optional[str] = None


@dataclass
class LinkCheck:
    url: str
    state: str
    summary: Optional[str] = None
    normalized_url: Optional[str] = None
    checked_at: Optional[str] = None
    expires_at: Optional[str] = None
    cache_hit: bool = False


class PansouSearchEngine:
    def __init__(
        self, base_url: str, proxy: Optional[str] = None, token: Optional[str] = None,
        transport: Any = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.proxy = None if self._is_private_endpoint(self.base_url) else proxy
        self.token = (token or "").strip() or None
        self.transport = transport

    @staticmethod
    def _is_private_endpoint(base_url: str) -> bool:
        host = (urlsplit(base_url).hostname or "").lower()
        if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
            return True
        try:
            address = ipaddress.ip_address(host)
            return address.is_private or address.is_loopback or address.is_link_local
        except ValueError:
            return False

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            proxy=self.proxy,
            limits=httpx.Limits(max_keepalive_connections=3, max_connections=5),
            timeout=45.0,
            transport=self.transport,
            headers=self._headers(),
        )

    async def search(self, query: str, season: Optional[int] = None) -> List[ResourceHit]:
        full_query = f"{query} S{season}" if season else query
        payload = {
            "kw": full_query, "res": "merge", "src": "all",
            "cloud_types": ["115"], "refresh": False,
        }
        async with self._client() as client:
            try:
                response = await client.post(f"{self.base_url}/api/search", json=payload)
                response.raise_for_status()
                return self._parse(response.json())
            except httpx.HTTPStatusError as exc:
                retry_after = exc.response.headers.get("Retry-After")
                raise PansouSearchError(
                    "盘搜服务暂时不可用", exc.response.status_code,
                    int(retry_after) if retry_after and retry_after.isdigit() else None,
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("PanSou search failed: %s", type(exc).__name__)
                raise PansouSearchError("盘搜服务暂时不可用") from exc

    async def health(self) -> Dict[str, Any]:
        async with self._client() as client:
            try:
                response = await client.get(f"{self.base_url}/api/health")
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("invalid health response")
                return data
            except httpx.HTTPStatusError as exc:
                raise PansouSearchError(
                    "盘搜健康检查失败", exc.response.status_code
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("PanSou health check failed: %s", type(exc).__name__)
                raise PansouSearchError("盘搜健康检查失败") from exc

    async def check_links(self, items: Iterable[Dict[str, str]]) -> List[LinkCheck]:
        request_items = [item for item in items if item.get("url")]
        if not request_items:
            return []
        async with self._client() as client:
            try:
                response = await client.post(
                    f"{self.base_url}/api/check/links", json={"items": request_items}
                )
                response.raise_for_status()
                data = response.json()
            except httpx.HTTPStatusError as exc:
                retry_after = exc.response.headers.get("Retry-After")
                raise PansouSearchError(
                    "盘搜链接检测失败", exc.response.status_code,
                    int(retry_after) if retry_after and retry_after.isdigit() else None,
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("PanSou link check failed: %s", type(exc).__name__)
                raise PansouSearchError("盘搜链接检测失败") from exc
        rows = self._link_check_rows(data)
        if not isinstance(rows, list):
            raise PansouSearchError("盘搜链接检测返回格式错误")
        checks = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("url"):
                continue
            state = str(row.get("state") or "uncertain").lower()
            checks.append(LinkCheck(
                url=str(row["url"]), state=state if state in {"ok", "bad", "locked", "unsupported", "uncertain"} else "uncertain",
                summary=str(row.get("summary") or "") or None,
                normalized_url=str(row.get("normalized_url") or "") or None,
                checked_at=self._normalize_timestamp(row.get("checked_at")) or datetime.now(timezone.utc).isoformat(),
                expires_at=self._normalize_timestamp(row.get("expires_at")),
                cache_hit=bool(row.get("cache_hit")),
            ))
        return checks

    @staticmethod
    def _link_check_rows(payload: Any) -> Any:
        """Accept the response envelopes used by released PanSou versions.

        PanSou currently returns ``{"results": [...]}`` from
        ``/api/check/links``. Earlier versions documented ``data`` and some
        reverse proxies unwrap the envelope entirely, so keep all of those
        shapes compatible instead of failing a whole resource-check job.
        """
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return payload
        for key in ("results", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = PansouSearchEngine._link_check_rows(value)
                if isinstance(nested, list):
                    return nested
        return payload

    @staticmethod
    def _normalize_timestamp(value: Any) -> Optional[str]:
        """Convert Unix seconds or milliseconds to the ISO strings we persist."""
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()):
            try:
                timestamp = float(value)
                if timestamp > 10_000_000_000:
                    timestamp /= 1000
                return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
        return str(value)

    @staticmethod
    def split_share_link(link: str) -> Dict[str, str]:
        """Turn the legacy URL-with-password storage shape into PanSou input."""
        parts = urlsplit(link)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        password = next((value for key, value in pairs if key.lower() == "password"), "")
        clean = [(key, value) for key, value in pairs if key.lower() != "password"]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(clean), ""))
        return {"disk_type": "115", "url": url, **({"password": password} if password else {})}

    @staticmethod
    def _parse(payload: Any) -> List[ResourceHit]:
        hits: List[ResourceHit] = []
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            data = payload["data"]
            grouped = data.get("merged_by_type") or data.get("mergedByType")
            if isinstance(grouped, dict):
                for item in grouped.get("115", []) or []:
                    if not isinstance(item, dict) or not item.get("url"):
                        continue
                    raw = str(item["url"])
                    link = raw if raw.lower().startswith(("http", "magnet", "ed2k")) else f"code115://{raw}"
                    password = str(item.get("password") or "").strip()
                    if password:
                        link += ("&" if "?" in link else "?") + f"password={quote(password)}"
                    hits.append(ResourceHit(
                        title=str(item.get("note") or item.get("title") or "115 资源"), link=link,
                        source=str(item.get("source") or item.get("channel") or "盘搜"),
                        published_at=str(item.get("datetime") or "") or None,
                        work_title=str(item.get("work_title") or item.get("workTitle") or "") or None,
                        password=password or None,
                    ))
                return hits
        items = payload if isinstance(payload, list) else (payload or {}).get("data", []) if isinstance(payload, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            raw_value = item.get("url") or item.get("link") or item.get("path")
            if raw_value:
                raw = str(raw_value)
                link = raw if raw.lower().startswith(("http", "magnet", "ed2k")) else f"code115://{raw}"
                hits.append(ResourceHit(str(item.get("title") or item.get("name") or "115 资源"), link))
        return hits

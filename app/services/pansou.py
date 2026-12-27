import ipaddress
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, quote, urlencode, urlunsplit

import httpx

from app.domain import is_115_share, safe_urlsplit
from app.retry_after import retry_seconds
from app.services.http_clients import service_client


logger = logging.getLogger("pansou")

# The cloud types this service can actually ingest.  A 115 share is received
# into the drive; an ed2k or magnet link is handed to 115 as an offline
# download.  Everything else PanSou aggregates -- quark, aliyun, baidu, 123 --
# would be a result we could not act on.
SEARCH_CLOUD_TYPES = ("115", "ed2k", "magnet")

# 与 ``domain.normalize_title`` 同一个字符集：本地分类比标题时本来就不看这些字符。
_KEYWORD_SEPARATORS = re.compile(r"[^\w㐀-鿿]+")


def pansou_keyword(query: str) -> str:
    """把作品名里的标点换成空格，再交给 PanSou。

    PanSou 按空格切词，逐词去资源标题里找。标点原样发过去就粘在词上：订阅名
    「八仙！」要求资源标题里也恰好写着全角叹号，2026-09-14 实测 0 条，而「八仙」
    搜得到。换成空格而不是删掉，是为了「灵魂摆渡·蝴蝶梦」拆成两个词后，标题写
    「灵魂摆渡之蝴蝶梦」的也能命中——召回宽一点无妨，认不认得由本地分类说了算。
    整串都是标点时原样返回，空关键词不能发出去。
    """

    normalized = unicodedata.normalize("NFKC", query or "")
    keyword = " ".join(_KEYWORD_SEPARATORS.sub(" ", normalized).split())
    return keyword or (query or "").strip()


class PansouSearchError(RuntimeError):
    """PanSou is unavailable or rejected the request."""

    def __init__(
        self, message: str, status_code: Optional[int] = None,
        retry_after: Optional[int] = None, *, error_code: str = "unavailable",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.error_code = "rate_limited" if status_code == 429 else error_code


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
        normalized_proxy = (proxy or "").strip() or None
        self.proxy = None if self._is_private_endpoint(self.base_url) else normalized_proxy
        self.token = (token or "").strip() or None
        self.transport = transport

    @staticmethod
    def _is_private_endpoint(base_url: str) -> bool:
        host = (safe_urlsplit(base_url).hostname or "").lower()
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
        )

    async def search(
        self, query: str, season: Optional[int] = None, *, refresh: bool = False,
    ) -> List[ResourceHit]:
        """Search PanSou for one work.  ``season`` narrows nothing and is ignored.

        PanSou matches every word of the keyword against the resource caption.
        Captions say "S01E228" or "更新至238集"; none of them contain the token
        "S1", so appending the season to the keyword matched nothing at all --
        it turned a search that finds hundreds of shares into one that finds
        zero.  The season still has to be honoured, but it is honoured later,
        where the catalog reads the episodes a resource actually covers.
        """

        payload = {
            "kw": pansou_keyword(query), "res": "merge", "src": "all",
            "cloud_types": list(SEARCH_CLOUD_TYPES), "refresh": refresh,
        }
        try:
            async with service_client("pansou", self.proxy, self._client, reuse=self.transport is None) as client:
                response = await client.post(f"{self.base_url}/api/search", headers=self._headers(), json=payload)
                response.raise_for_status()
                return self._parse_search_response(response)
        except httpx.HTTPStatusError as exc:
            retry_after = exc.response.headers.get("Retry-After")
            raise PansouSearchError(
                "盘搜服务暂时不可用", exc.response.status_code,
                retry_seconds(retry_after, datetime.now(timezone.utc)),
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("PanSou search failed: %s", type(exc).__name__)
            raise PansouSearchError("盘搜服务暂时不可用") from exc

    def _parse_search_response(self, response: httpx.Response) -> list[ResourceHit]:
        try:
            document = response.json()
        except ValueError as exc:
            logger.warning("PanSou 响应无法解析 HTTP=%d bytes=%d", response.status_code, len(response.content))
            raise PansouSearchError("盘搜查询结果格式异常", error_code="invalid_response") from exc
        try:
            return self._parse(document)
        except PansouSearchError as exc:
            # Never log captions, links, passwords, query text or arbitrary provider messages.
            data = document.get("data", document) if isinstance(document, dict) else document
            fields = ("total", "merged_by_type", "mergedByType", "results")
            shape = [key for key in fields if isinstance(data, dict) and key in data]
            total = data.get("total") if isinstance(data, dict) else None
            code = document.get("code") if isinstance(document, dict) else None
            logger.warning(
                "PanSou 查询异常 %s HTTP=%d bytes=%d code=%s fields=%s total=%s",
                exc.error_code, response.status_code, len(response.content),
                code if type(code) is int else "-", shape, total if type(total) is int else "-",
            )
            raise

    async def health(self, *, reuse: bool = True) -> Dict[str, Any]:
        try:
            async with service_client("pansou", self.proxy, self._client, reuse=reuse and self.transport is None) as client:
                response = await client.get(f"{self.base_url}/api/health", headers=self._headers())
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
        try:
            async with service_client("pansou", self.proxy, self._client, reuse=self.transport is None) as client:
                response = await client.post(
                    f"{self.base_url}/api/check/links", headers=self._headers(), json={"items": request_items}
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            retry_after = exc.response.headers.get("Retry-After")
            raise PansouSearchError(
                "盘搜链接检测失败", exc.response.status_code,
                retry_seconds(retry_after, datetime.now(timezone.utc)),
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
        parts = safe_urlsplit(link)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        password = next((value for key, value in pairs if key.lower() == "password"), "")
        clean = [(key, value) for key, value in pairs if key.lower() != "password"]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(clean), ""))
        return {"disk_type": "115", "url": url, **({"password": password} if password else {})}

    @staticmethod
    def _search_rows(payload: Any) -> list:
        # PanSou omits empty merged_by_type/results. Only accept its explicit
        # success envelope with a numeric zero. A missing result alone proves nothing.
        data = payload
        if isinstance(payload, dict):
            code = str(payload.get("code", 0))
            if code not in {"0", "200"} or payload.get("success") is False or payload.get("error"):
                raise PansouSearchError("盘搜查询失败", 429 if code == "429" else None, error_code="provider_error")
            data = payload.get("data", payload)
            if (type(payload.get("code")) is int and payload["code"] == 0
                    and payload.get("message") == "success" and payload.keys() == {"code", "message", "data"}
                    and isinstance(data, dict) and data.keys() == {"total"}
                    and type(data["total"]) is int and data["total"] == 0):
                return []
        if isinstance(data, list):
            return data
        if not isinstance(data, dict):
            raise PansouSearchError("盘搜查询结果格式异常", error_code="invalid_response")
        grouped = data.get("merged_by_type", data.get("mergedByType"))
        if not isinstance(grouped, dict):
            raise PansouSearchError("盘搜查询结果格式异常", error_code="invalid_response")
        rows = []
        for cloud_type in SEARCH_CLOUD_TYPES:
            items = grouped.get(cloud_type, [])
            if not isinstance(items, list):
                raise PansouSearchError("盘搜查询结果格式异常", error_code="invalid_response")
            rows.extend(items)
        return rows

    @staticmethod
    def _parse(payload: Any) -> List[ResourceHit]:
        hits: List[ResourceHit] = []
        rows = PansouSearchEngine._search_rows(payload)
        for item in rows:
            if not isinstance(item, dict):
                continue
            raw = item.get("url") or item.get("link") or item.get("path")
            if not isinstance(raw, str) or not raw.strip():
                continue
            link = raw.strip()
            if re.fullmatch(r"[a-zA-Z0-9_-]+", link):
                link = f"code115://{link}"
            share = is_115_share(link, allow_code115=True)
            if not share and not link.lower().startswith(("magnet:?", "ed2k://")):
                continue
            password = str(item.get("password") or "").strip() if share else None
            if password:
                link += ("&" if "?" in link else "?") + f"password={quote(password)}"
            hits.append(ResourceHit(
                title=str(item.get("note") or item.get("title") or item.get("name") or "115 资源"),
                link=link,
                source=str(item.get("source") or item.get("channel") or "盘搜"),
                published_at=str(item.get("datetime") or "") or None,
                work_title=str(item.get("work_title") or item.get("workTitle") or "") or None,
                password=password or None,
            ))
        if rows and not hits:
            raise PansouSearchError("盘搜查询结果缺少可识别的链接", error_code="invalid_response")
        return hits

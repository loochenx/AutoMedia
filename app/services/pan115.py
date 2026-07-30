import httpx
import json
import logging
import re
from typing import Callable, List, Dict, Any, Optional
from urllib.parse import urlparse, parse_qs
from app.services.pan115_guard import Pan115GuardRegistry

logger = logging.getLogger("pan115")


class Pan115ShareInvalidError(RuntimeError):
    """The selected share cannot be accepted and must not enter transfer polling."""

    def __init__(self, message: str, code: str = "share_expired"):
        super().__init__(message)
        self.code = code


class Pan115AccessCodeError(RuntimeError):
    """The share exists but this particular origin supplied a wrong access code."""


class Pan115ShareUncertainError(RuntimeError):
    """115 rejected a share request without an authoritative invalid state."""


class Pan115DirectoryError(RuntimeError):
    """A safe, stable directory-operation error for task events and logs."""

    code = "directory_check_unconfirmed"

    def __init__(self, detail: str):
        super().__init__(detail)


class Pan115DirectoryResponseError(Pan115DirectoryError):
    """115 accepted a directory lookup but did not expose a usable directory ID."""

    code = "directory_response_invalid"

    def __init__(self):
        super().__init__("115 目录响应格式异常")


class Pan115DirectoryAlreadyExistsError(Pan115DirectoryError):
    """A concurrent directory creation may have won; callers must re-read it."""

    code = "directory_already_exists"

    def __init__(self):
        super().__init__("115 返回目录已存在")


PERMANENT_SHARE_CODES = {
    "share_expired": "share_expired",
    "expired": "share_expired",
    "share_cancelled": "share_cancelled",
    "share_canceled": "share_cancelled",
    "cancelled": "share_cancelled",
    "canceled": "share_cancelled",
}
PERMANENT_SHARE_MESSAGES = {
    "分享已失效": "share_expired",
    "该分享已失效": "share_expired",
    "分享链接已失效": "share_expired",
    "分享已过期": "share_expired",
    "该分享已过期": "share_expired",
    "分享已取消": "share_cancelled",
    "该分享已取消": "share_cancelled",
}
DUPLICATE_SHARE_ERRNOS = {"4100024"}


def safe_share_response_code(payload: Dict[str, Any]) -> Optional[str]:
    """Return a small diagnostic code without retaining a provider response body."""

    for key in ("error_code", "errcode", "errno", "code"):
        value = str(payload.get(key) or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
            return value
    return None


def classify_share_failure(payload: Dict[str, Any]) -> str:
    """Classify only explicit 115 share states; ambiguous text stays recoverable."""
    for key in ("error_code", "errcode", "code", "errno"):
        raw = str(payload.get(key) or "").strip().lower()
        if raw in PERMANENT_SHARE_CODES:
            return PERMANENT_SHARE_CODES[raw]
    data: Dict[str, Any] = (
        payload["data"] if isinstance(payload.get("data"), dict) else {}
    )
    if payload.get("expired") is True or data.get("expired") is True:
        return "share_expired"
    if payload.get("cancelled") is True or data.get("cancelled") is True:
        return "share_cancelled"
    message = str(
        payload.get("error") or payload.get("message") or payload.get("msg") or ""
    ).strip()
    if message in PERMANENT_SHARE_MESSAGES:
        return PERMANENT_SHARE_MESSAGES[message]
    if message in {
        "提取码错误", "访问码错误", "密码错误", "请输入正确的访问码",
    }:
        return "access_code_invalid"
    return "share_unavailable_uncertain"


def get_httpx_client(proxy: Optional[str] = None) -> httpx.AsyncClient:
    """Helper to create an async client with optional HTTP proxy."""
    # httpx automatically respects http_proxy/https_proxy env variables if proxy is not explicitly passed.
    # But if proxy is passed from AppConfig, we will use it explicitly.
    limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
    if proxy and proxy.strip():
        return httpx.AsyncClient(proxy=proxy.strip(), limits=limits, timeout=30.0)
    return httpx.AsyncClient(limits=limits, timeout=30.0)

class CloudProviderUnsupportedError(Exception):
    """Raised when a cloud provider does not support a specific file operation."""
    pass

class CloudFile:
    def __init__(self, id: str, name: str, path: str, size: int, is_directory: bool, modified_at: Optional[str] = None, pickcode: Optional[str] = None):
        self.id = id
        self.name = name
        self.path = path
        self.size = size
        self.is_directory = is_directory
        self.modified_at = modified_at
        self.pickcode = pickcode

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "isDirectory": self.is_directory,
            "modifiedAt": self.modified_at,
            "pickcode": self.pickcode
        }

class Pan115Client:
    def __init__(self, instance_id: str, name: str, config: Dict[str, Any], proxy: Optional[str] = None):
        self.instance_id = instance_id
        self.name = name
        self.app_id = config.get("appId", "")
        self.app_name = config.get("appName", "mediavault")
        self.cookie = config.get("cookie", "")
        self.proxy = proxy
        self.guard = Pan115GuardRegistry.get(instance_id)

    def _apply_cookie(self, headers: Dict[str, str]) -> Dict[str, str]:
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    async def _request(
        self,
        method: str,
        url: str,
        *,
        kind: str = "read",
        priority: int = 20,
        cache_key: Optional[str] = None,
        cache_ttl: float = 0,
        cache_predicate: Optional[Callable[[httpx.Response], bool]] = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """The only network entry point for authenticated 115 requests."""
        async def operation() -> httpx.Response:
            async with get_httpx_client(self.proxy) as client:
                return await client.request(method, url, **kwargs)

        response = await self.guard.execute(
            operation,
            kind=kind,
            priority=priority,
            cache_key=cache_key,
            cache_ttl=cache_ttl,
            cache_predicate=cache_predicate,
        )
        response.raise_for_status()
        try:
            self.guard.inspect_payload(response.json())
        except json.JSONDecodeError:
            pass
        return response

    async def list(self, path: str) -> List[CloudFile]:
        headers = self._apply_cookie({"User-Agent": "Mozilla/5.0"})
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p.startswith("/") and clean_p != "":
            clean_p = "/" + clean_p
        cid = await self.get_dir_id(clean_p)

        resp = await self._request(
            "GET",
            "https://webapi.115.com/files",
            params={"aid": "1", "cid": cid, "show_dir": "1", "limit": "1000"},
            headers=headers,
            cache_key=f"list:{cid}",
            cache_ttl=110,
        )
        r = resp.json()
        if not r.get("state"):
            logger.error(f"115 list error for {path}: {r.get('error') or r.get('message')}")
            return []

        files = []
        for row in r.get("data", []):
            is_dir = "fid" not in row or str(row.get("file_type", "")) == "0"
            fid = str(row.get("fid") or row.get("cid"))
            fname = str(row.get("n") or "")
            fsize = int(row.get("s") or 0)
            fpath = clean_p.rstrip("/") + "/" + fname
            files.append(CloudFile(
                id=fid,
                name=fname,
                path=fpath,
                size=fsize,
                is_directory=is_dir,
                pickcode=row.get("pc", "")
            ))
        return files

    async def folders(self, cid: str = "0") -> Dict[str, Any]:
        headers = self._apply_cookie({"User-Agent": "Mozilla/5.0"})
        resp = await self._request(
            "GET",
            "https://webapi.115.com/files",
            params={"cid": cid, "show_dir": "1", "limit": "1000"},
            headers=headers,
            cache_key=f"folders:{cid}",
            cache_ttl=120,
        )
        payload = resp.json()
        if not payload.get("state"):
            raise RuntimeError("115 获取文件夹失败")
        folders = []
        for row in payload.get("data", []):
            is_dir = ("cid" in row) or row.get("fc") == "0" or row.get("file_type") == 0
            if is_dir and row.get("n"):
                folders.append({
                    "cid": str(row.get("cid") or row.get("fid") or ""),
                    "name": str(row.get("n") or row.get("fn")),
                    "pid": str(row.get("pid") or cid),
                })
        crumbs = [
            {"cid": str(item.get("cid") or "0"), "name": str(item.get("name"))}
            for item in payload.get("path", [])
            if isinstance(item, dict) and item.get("name")
        ]
        return {"currentCid": cid, "folders": folders, "crumbs": crumbs}

    async def search(self, query: str, path: Optional[str] = None) -> List[CloudFile]:
        headers = self._apply_cookie({})
        resp = await self._request(
            "GET",
            "https://proapi.115.com/files/search",
            params={"search_value": query, "limit": "100"},
            headers=headers,
            cache_key=f"search:{query}",
            cache_ttl=60,
        )
        r = resp.json()
        if not r.get("state"):
            logger.error(f"115 search error: {r.get('message')}")
            return []

        files = []
        for row in r.get("data", []):
            files.append(CloudFile(
                id=row["fid"],
                name=row["fn"],
                path=row.get("path") or ((path or "").rstrip("/") + "/" + row["fn"]),
                size=int(row.get("fs") or 0),
                is_directory=row.get("fc") == "0",
                modified_at=row.get("upldr"),
                pickcode=row.get("pc")
            ))
        return files

    async def direct_link(self, pickcode: str, path: str) -> str:
        headers = self._apply_cookie({"Content-Type": "application/json"})
        resp = await self._request(
            "POST",
            "https://proapi.115.com/files/download_url_with_pc",
            json={"pickcode": pickcode},
            headers=headers,
            priority=0,
            cache_key=f"direct:{pickcode}",
            cache_ttl=60,
        )
        r = resp.json()
        if not r.get("state"):
            raise Exception(f"115 direct link error: {r.get('message') or r.get('errno')}")
        url = r.get("data", {}).get("url")
        if not url:
            raise Exception("115 direct link missing URL in response")
        return url

    async def export_tree(self, root_path: str) -> List[CloudFile]:
        headers = self._apply_cookie({})
        resp = await self._request(
            "GET",
            "https://webapi.115.com/files/get_dir",
            params={"path": root_path},
            headers=headers,
            cache_key=f"tree:{root_path}",
            cache_ttl=120,
        )
        r = resp.json()
        if not r.get("state"):
            logger.error(f"115 exportTree error: {r.get('message')}")
            return []
        files = []
        for row in r.get("data", {}).get("files", []):
            files.append(CloudFile(
                id=row["file_id"],
                name=row["file_name"],
                path=row.get("path") or (root_path.rstrip("/") + "/" + row["file_name"]),
                size=int(row.get("file_size") or 0),
                is_directory=row.get("is_dir", False),
                modified_at=row.get("mtime"),
                pickcode=row.get("pick_code")
            ))
        return files

    @staticmethod
    def _directory_id(payload: Dict[str, Any]) -> Optional[str]:
        """Read every documented directory-ID shape without accepting empty values."""
        sources = [payload]
        if isinstance(payload.get("data"), dict):
            sources.append(payload["data"])
        for source in sources:
            for field in ("id", "cid", "file_id"):
                value = source.get(field)
                if isinstance(value, bool) or value is None:
                    continue
                if isinstance(value, (str, int)):
                    directory_id = str(value).strip()
                    if directory_id and directory_id.lower() not in {"none", "null", "undefined"}:
                        return directory_id
        return None

    @classmethod
    def _cacheable_directory_response(cls, response: httpx.Response) -> bool:
        try:
            payload = response.json()
        except json.JSONDecodeError:
            return False
        return isinstance(payload, dict) and payload.get("state") in (True, 1) and bool(
            cls._directory_id(payload)
        )

    @staticmethod
    def _directory_not_found(payload: Dict[str, Any]) -> bool:
        message = str(payload.get("error") or payload.get("message") or "").lower()
        return any(token in message for token in ("不存在", "not exist", "not found"))

    @staticmethod
    def _directory_already_exists(payload: Dict[str, Any]) -> bool:
        message = str(payload.get("error") or payload.get("message") or "").lower()
        return any(token in message for token in ("已存在", "already exists", "already exist"))

    async def get_dir_id(self, path: str) -> str:
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p or clean_p == "/":
            return "0"
        if not clean_p.startswith("/"):
            clean_p = "/" + clean_p

        headers = self._apply_cookie({})
        resp = await self._request(
            "GET",
            "https://webapi.115.com/files/getid",
            params={"path": clean_p},
            headers=headers,
            priority=15,
            cache_key=f"dir-id:{clean_p}",
            cache_ttl=600,
            cache_predicate=self._cacheable_directory_response,
        )
        r = resp.json()
        if r.get("state") in (True, 1):
            directory_id = self._directory_id(r)
            if directory_id:
                return directory_id
            raise Pan115DirectoryResponseError()
        if self._directory_not_found(r):
            raise FileNotFoundError(clean_p)
        raise Pan115DirectoryError("115 未明确确认目录状态")

    async def mkdir(self, pid: str, cname: str) -> str:
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {"pid": pid, "cname": cname}
        resp = await self._request(
            "POST", "https://webapi.115.com/files/add", data=data, headers=headers,
            kind="write", priority=30,
        )
        r = resp.json()
        if r.get("state"):
            directory_id = self._directory_id(r)
            if not directory_id:
                if self._directory_already_exists(r):
                    raise Pan115DirectoryAlreadyExistsError()
                raise Pan115DirectoryResponseError()
            self.invalidate_directory_cache(pid)
            self.invalidate_directory_cache(directory_id)
            return directory_id
        if self._directory_already_exists(r):
            raise Pan115DirectoryAlreadyExistsError()
        raise Pan115DirectoryError("115 未明确确认目录创建状态")

    async def ensure_dir_id(self, path: str) -> str:
        clean_p = (path or "").replace("/根目录", "").strip()
        if not clean_p or clean_p == "/":
            return "0"
        if not clean_p.startswith("/"):
            clean_p = "/" + clean_p

        try:
            return await self.get_dir_id(clean_p)
        except FileNotFoundError:
            parts = [p for p in clean_p.split("/") if p]
            current_id = "0"
            curr_path = ""
            for part in parts:
                curr_path += "/" + part
                try:
                    current_id = await self.get_dir_id(curr_path)
                except FileNotFoundError:
                    try:
                        current_id = await self.mkdir(current_id, part)
                    except Pan115DirectoryAlreadyExistsError:
                        self.invalidate_directory_path_cache(curr_path)
                        current_id = await self.get_dir_id(curr_path)
                    self.invalidate_directory_path_cache(curr_path)
            return current_id

    async def rename_file(self, fid: str, new_name: str):
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {"fid": fid, "file_name": new_name}
        await self._request(
            "POST", "https://webapi.115.com/files/edit", data=data, headers=headers,
            kind="write", priority=30,
        )

    def invalidate_directory_cache(self, cid: str) -> None:
        self.guard.invalidate_cache(f"list:{cid}", f"folders:{cid}")

    def invalidate_directory_path_cache(self, *paths: str) -> None:
        for path in paths:
            clean_p = (path or "").replace("/根目录", "").strip()
            if clean_p and not clean_p.startswith("/"):
                clean_p = "/" + clean_p
            if clean_p:
                self.guard.invalidate_cache(f"dir-id:{clean_p}")

    async def move_file_id(self, fid: str, to_cid: str):
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {"fid[0]": fid, "pid": to_cid, "files_id": fid}
        await self._request(
            "POST", "https://webapi.115.com/files/move", data=data, headers=headers,
            kind="write", priority=30,
        )
        self.invalidate_directory_cache(to_cid)

    async def share_receive(self, share_code: str, receive_code: str, cid: str):
        headers = self._apply_cookie({"Content-Type": "application/x-www-form-urlencoded"})
        data = {
            "share_code": share_code,
            "receive_code": receive_code,
            "cid": cid,
            "is_check": "0"
        }
        resp = await self._request(
            "POST", "https://webapi.115.com/share/receive", data=data, headers=headers,
            kind="write", priority=30,
        )
        r = resp.json()
        if not r.get("state"):
            if safe_share_response_code(r) in DUPLICATE_SHARE_ERRNOS:
                logger.info("115 share receive reported an already-received share")
                return
            err_msg = str(r.get("error") or r.get("message") or "115 分享接收失败")
            if "重复" in err_msg or "已存在" in err_msg:
                return
            failure = classify_share_failure(r)
            if failure == "access_code_invalid":
                logger.warning("115 share receive rejected because its access code is invalid")
                raise Pan115AccessCodeError("115 分享访问码无效")
            if failure in {"share_expired", "share_cancelled"}:
                logger.warning("115 share receive rejected because the selected share is unavailable")
                raise Pan115ShareInvalidError("115 分享链接已明确失效或取消", failure)
            code = safe_share_response_code(r)
            suffix = f"（错误码 {code}）" if code else ""
            raise Pan115ShareUncertainError(
                f"115 分享接收被拒绝，未明确确认失效{suffix}"
            )

    @staticmethod
    def _share_credentials(url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        if parsed.scheme.lower() == "code115":
            share_code = (parsed.netloc or parsed.path).strip("/")
        else:
            share_code = parsed.path.split("/s/")[-1].split("/")[0].strip("/")
        query = parse_qs(parsed.query)
        receive_code = next(
            (
                query[key][0]
                for key in ("password", "pwd", "code", "receive_code", "p")
                if query.get(key)
            ),
            "",
        )
        return share_code, receive_code

    async def validate_share(self, url: str) -> Dict[str, Any]:
        """Read share metadata without receiving or moving any file."""
        share_code, receive_code = self._share_credentials(url)
        if not share_code:
            raise Pan115ShareUncertainError("无法识别 115 分享码")
        headers = self._apply_cookie({"User-Agent": "Mozilla/5.0"})
        response = await self._request(
            "GET",
            "https://webapi.115.com/share/snap",
            params={
                "share_code": share_code,
                "receive_code": receive_code,
                "cid": "0",
                "offset": "0",
                "limit": "1",
            },
            headers=headers,
            kind="read",
            priority=10,
        )
        payload = response.json()
        if payload.get("state"):
            return {"state": "ok", "shareCode": share_code}
        failure = classify_share_failure(payload)
        if failure == "access_code_invalid":
            raise Pan115AccessCodeError("115 分享访问码无效")
        if failure in {"share_expired", "share_cancelled"}:
            raise Pan115ShareInvalidError("115 分享链接已明确失效或取消", failure)
        raise Pan115ShareUncertainError("115 未明确确认分享状态，已保留原状态")

    async def offload(self, url: str, remote_path: str):
        # Check if 115 share URL
        parsed = urlparse(url)
        netloc_lower = parsed.netloc.lower()
        is_code_link = parsed.scheme.lower() == "code115"
        is_115_share = is_code_link or (
            any(d in netloc_lower for d in ["115.com", "115.cn", "115cdn.com", "115p.com", "115cdn.cn", "anxia.com"])
            and "/s/" in parsed.path
        )
        if is_115_share:
            share_code, receive_code = self._share_credentials(url)
            if not receive_code and "#" in url:
                frag = url.split("#")[-1]
                if "=" in frag:
                    receive_code = frag.split("=")[-1]
                else:
                    receive_code = frag

            cid = await self.ensure_dir_id(remote_path)
            await self.share_receive(share_code, receive_code, cid)
            logger.info("115 share transfer accepted for CID %s", cid)
            return {"type": "share", "share_code": share_code, "target_cid": cid}

        # Regular magnet / offline downurl
        cid = await self.ensure_dir_id(remote_path)
        headers = self._apply_cookie({})
        resp = await self._request(
            "POST",
            "https://115.com/web/lixian/?ct=lixian&ac=add_task_url",
            data={"url": url, "wp_path_id": cid}, headers=headers,
            kind="write", priority=30,
        )
        r = resp.json()
        if not r.get("state"):
            raise Exception(f"115 offline add task failed: {r.get('error_msg') or r.get('errno')}")

    async def move(self, from_path: str, to_path: str):
        await self._write_op("move", from_path, to_path)

    async def copy(self, from_path: str, to_path: str):
        await self._write_op("copy", from_path, to_path)

    async def delete(self, path: str):
        await self._write_op("delete", path)

    async def recycle(self, path: str):
        await self.delete(path)

    async def share(self, path: str) -> str:
        headers = self._apply_cookie({"Content-Type": "application/json"})
        resp = await self._request(
            "POST", "https://proapi.115.com/share/send", json={"path": path}, headers=headers,
            kind="write", priority=30,
        )
        r = resp.json()
        share_url = r.get("data", {}).get("share_url")
        if not share_url:
            raise Exception(f"115 share failed: errno={r.get('errno', '?')}")
        return share_url

    async def _write_op(self, endpoint: str, from_path: str, to_path: Optional[str] = None):
        headers = self._apply_cookie({"Content-Type": "application/json"})
        body = {"from": from_path}
        if to_path:
            body["to"] = to_path
        await self._request(
            "POST", f"https://proapi.115.com/files/{endpoint}", json=body, headers=headers,
            kind="write", priority=30,
        )

    async def ping(self) -> bool:
        headers = self._apply_cookie({})
        try:
            resp = await self._request(
                "GET", "https://webapi.115.com/files/index_info", headers=headers,
                timeout=5.0, priority=10, cache_key="ping", cache_ttl=60,
            )
            r = resp.json()
            return r.get("state") in (True, 1)
        except Exception as e:
            logger.error(f"115 ping failed: {e}")
            return False


class OpenListClient:
    def __init__(self, instance_id: str, name: str, config: Dict[str, Any], proxy: Optional[str] = None):
        self.instance_id = instance_id
        self.name = name
        self.base_url = config.get("baseURL", "").rstrip("/")
        self.token = config.get("token", "")
        self.path_map = config.get("pathMap", {})
        self.proxy = proxy

    def _mapped(self, path: str) -> str:
        for k, v in self.path_map.items():
            if path.startswith(k):
                return v + path[len(k):]
        return path

    async def list(self, path: str) -> List[CloudFile]:
        headers = {"Authorization": self.token}
        async with get_httpx_client(self.proxy) as client:
            resp = await client.get(
                f"{self.base_url}/api/v1/fs/list",
                params={"path": self._mapped(path)},
                headers=headers
            )
            resp.raise_for_status()
            r = resp.json()

            files = []
            for item in r.get("data", {}).get("content", []) or []:
                files.append(CloudFile(
                    id=item.get("id") or item["name"],
                    name=item["name"],
                    path=path.rstrip("/") + "/" + item["name"],
                    size=item["size"],
                    is_directory=item["is_dir"],
                    modified_at=item.get("modified")
                ))
            return files

    async def search(self, query: str, path: Optional[str] = None) -> List[CloudFile]:
        headers = {"Authorization": self.token}
        async with get_httpx_client(self.proxy) as client:
            resp = await client.get(
                f"{self.base_url}/api/v1/fs/search",
                params={"keywords": query, "path": self._mapped(path or "/")},
                headers=headers
            )
            resp.raise_for_status()
            r = resp.json()

            files = []
            for item in r.get("data", []) or []:
                files.append(CloudFile(
                    id=item["path"],
                    name=item["name"],
                    path=item["path"],
                    size=item["size"],
                    is_directory=item["is_dir"]
                ))
            return files

    async def direct_link(self, pickcode: str, path: str) -> str:
        headers = {"Authorization": self.token}
        async with get_httpx_client(self.proxy) as client:
            resp = await client.get(
                f"{self.base_url}/api/v1/fs/get",
                params={"path": self._mapped(path)},
                headers=headers
            )
            resp.raise_for_status()
            r = resp.json()
            url = r.get("data", {}).get("raw", {}).get("url")
            if not url:
                raise Exception("OpenList direct link missing URL in response")
            return url

    async def export_tree(self, root_path: str) -> List[CloudFile]:
        out: List[CloudFile] = []
        await self._walk(root_path, out)
        return out

    async def _walk(self, path: str, out: List[CloudFile]):
        items = await self.list(path)
        for item in items:
            out.append(item)
            if item.is_directory:
                await self._walk(item.path, out)

    async def move(self, from_path: str, to_path: str):
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持移动 (move) 操作")

    async def copy(self, from_path: str, to_path: str):
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持复制 (copy) 操作")

    async def delete(self, path: str):
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持删除 (delete) 操作")

    async def recycle(self, path: str):
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持回收站 (recycle) 操作")

    async def share(self, path: str) -> str:
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持分享 (share) 操作")

    async def offload(self, url: str, remote_path: str):
        raise CloudProviderUnsupportedError("OpenList 云盘协议暂不支持离线下载 (offload) 操作")

    async def ping(self) -> bool:
        headers = {}
        if self.token:
            headers["Authorization"] = self.token
        try:
            async with get_httpx_client(self.proxy) as client:
                resp = await client.get(
                    f"{self.base_url}/api/v1/fs/list",
                    params={"path": self._mapped("/")},
                    headers=headers,
                    timeout=5.0
                )
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"OpenList ping failed: {e}")
            return False


def make_drive_client(instance: Dict[str, Any], config_dict: Dict[str, Any], proxy: Optional[str] = None):
    kind = instance["kind"]
    if kind == "pan115":
        return Pan115Client(instance["id"], instance["name"], config_dict, proxy)
    elif kind == "openlist":
        return OpenListClient(instance["id"], instance["name"], config_dict, proxy)
    else:
        raise ValueError(f"Unknown drive kind: {kind}")

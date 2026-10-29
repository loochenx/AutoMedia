"""Conservative, read-only evidence used by the manual 115 Temp import."""

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx

from app.services.pan115 import CloudFile
from app.services.pan115 import Pan115Client
from app.services.pan115_guard import Pan115TransientError


MANUAL_FOLDER = "人工入库"
MAX_FILES = 500
_SEASON = re.compile(r"(?:第\s*(\d{1,2})\s*季|\bS(?:eason)?\s*0*(\d{1,2})\b)", re.I)
_EXPLICIT = re.compile(r"\bS\s*0*(\d{1,2})\s*E\s*0*(\d{1,4})(?!\d)", re.I)
_BRACKET = re.compile(r"[\[【]\s*(\d{1,4})\s*[\]】]")
_CHINESE_EP = re.compile(r"第\s*(\d{1,4})\s*[集话]")
_FALSE_NUMBERS = {240, 360, 480, 720, 1080, 2160, 264, 265}
_MOVIE_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def confident_movie_match(group: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Only preselect a single film when its folder, title and year agree."""
    if group.get("kind") != "movie" or int(group.get("fileCount") or 0) != 1:
        return None
    years = {int(value) for value in _MOVIE_YEAR.findall(str(group.get("folder") or ""))}
    if len(years) != 1:
        return None
    year = next(iter(years))
    matches = [row for row in group.get("candidates") or []
               if row.get("kind") == "movie" and row.get("exact") is True
               and int(row.get("year") or 0) == year
               and str(row.get("releaseDate") or "").startswith(str(year))
               and int(row.get("id") or 0) > 0 and row.get("title")]
    return matches[0] if len(matches) == 1 else None


class TempPan115Client(Pan115Client):
    """NAS-direct Temp client: bounded retries on reads, never on writes."""

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        if method.upper() == "GET":
            # Dedupe decisions require a fresh listing. The ordinary 115
            # client caches successful directory pages for 110 seconds.
            kwargs["cache_key"] = None
            kwargs["cache_ttl"] = 0
        return await super()._request(method, url, **kwargs)

    async def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(3):
            try:
                return await getattr(super(), method)(*args, **kwargs)
            except (Pan115TransientError, httpx.TransportError):
                if attempt == 2:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))

    async def list(
        self, path: str, *, strict: bool = False, fresh: bool = False,
        max_items: int | None = None,
    ) -> list[CloudFile]:
        if max_items is not None:
            return await self._read("list", path, strict=strict, fresh=fresh, max_items=max_items)
        return await self._read("list", path, strict=strict, fresh=fresh)

    async def get_dir_id(self, path: str) -> str:
        return await self._read("get_dir_id", path)


def manual_root(temp_dir: str) -> str:
    return "/" + temp_dir.strip("/") + "/" + MANUAL_FOLDER


def group_key(path: str, root: str) -> str:
    relative = path.removeprefix(root.rstrip("/") + "/")
    parts = relative.split("/")
    if len(parts) == 1:
        return Path(parts[0]).stem
    if parts[0].lower() in {"movie", "tv", "电影", "剧集", "动漫", "综艺"}:
        return parts[0] + "/" + (parts[1] if len(parts) > 2 else Path(parts[1]).stem)
    return parts[0]


def group_title(path: str, root: str) -> str:
    name = group_key(path, root).rsplit("/", 1)[-1]
    if name.lower() in {"movie", "tv", "电影", "剧集", "动漫", "综艺"}:
        name = Path(path).stem
    bracketed = re.findall(r"[\[【]([^\]】]+)[\]】]", name)
    titles = [part for part in bracketed if re.search(r"[\u3400-\u9fff]", part)
              and not re.search(r"国漫|字幕|简体|繁体|内封|合集|剧场", part)]
    if titles:
        name = titles[0]
    name = re.sub(r"\{tmdb-\d+\}|\(\d{4}\)|（\d{4}）", " ", name)
    name = _SEASON.sub(" ", name)
    name = re.split(r"(?:\bS\d+E\d+\b|第\d+[集话]|1080[pPiI]?|2160[pPiI]?|720[pPiI]?|\b4K\b)", name)[0]
    return re.sub(r"[._\-\s]+", " ", name).strip(" []【】")[:80]


def episode_hint(name: str, group: str = "", assumed_season: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """Only explicit, non-range episode claims; bracket-only needs a season clue."""
    stem = Path(name).stem
    match = _EXPLICIT.search(stem)
    if match:
        return int(match.group(1)), int(match.group(2))
    seasons = {int(a or b) for a, b in _SEASON.findall(group + " " + stem)}
    if not seasons and assumed_season is not None:
        seasons = {int(assumed_season)}
    if len(seasons) != 1:
        return None
    matches = [int(value) for value in _CHINESE_EP.findall(stem)]
    if not matches:
        matches = [int(value) for value in _BRACKET.findall(stem)
                   if int(value) not in _FALSE_NUMBERS and int(value) < 2000]
    if len(matches) != 1 or matches[0] <= 0:
        return None
    return next(iter(seasons)), matches[0]


def cloud_snapshot(file: CloudFile) -> Dict[str, Any]:
    return {"id": file.id, "name": file.name, "path": file.path,
            "size": file.size, "modifiedAt": file.modified_at,
            "pickcode": file.pickcode, "parentId": file.parent_id}


def cloud_from_snapshot(row: Dict[str, Any]) -> CloudFile:
    return CloudFile(row["id"], row["name"], row["path"], int(row["size"] or 0),
                     False, row.get("modifiedAt"), row.get("pickcode"), row.get("parentId"))


def fingerprint(rows: list[Dict[str, Any]]) -> str:
    fields = [{key: row.get(key) for key in ("id", "name", "path", "size", "modifiedAt")}
              for row in rows]
    return hashlib.sha256(json.dumps(sorted(fields, key=lambda row: str(row["id"])),
                                     ensure_ascii=False, sort_keys=True).encode()).hexdigest()

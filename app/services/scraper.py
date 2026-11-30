"""Render local NFO metadata and artwork from the matched TMDB identity.

Series, season, episode and movie sidecars are stored next to their assets.
"""

import asyncio
import logging
import re
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.file_work import file_io, filesystem_work
from app.services.local_media import LocalMediaWrites
from app.services.strm import atomic_write_bytes, atomic_write_text
from app.services.local_media import unlink_bound_file
from app.contracts.media import (
    TMDB_FOLDER_ID as TMDB_FOLDER_ID,
    tmdb_id_from_folder as tmdb_id_from_folder,
)

logger = logging.getLogger("scraper")

DEFAULT_IMAGE_BASE_URL = "https://image.tmdb.org/t/p"

# AutoOrganizer writes "Season 3".  A padded or translated variant is some
# other tool's folder, and guessing at those is how you scrape the wrong season.
SEASON_FOLDER = re.compile(r"^Season\s+(\d+)$", re.I)
# Which episode a .strm holds is spelled in its own name, which is what lets a
# full-library sweep repair folders whose task rows are long gone.
EPISODE_IN_NAME = re.compile(r"S(\d{1,3})E(\d{1,4})", re.I)

# 播放器 keeps an episode's artwork beside it under the episode's own name, so an
# image whose media file is gone is stranded exactly like the NFO: it cannot
# keep one alive, and it goes when the NFO goes.  Folder-level artwork
# (poster.jpg, season01-poster.jpg, landscape.jpg) has no NFO of its own and is
# therefore never even considered.
_ARTWORK_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tbn"}

_XML_DECLARATION = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'


def _child(parent: ElementTree.Element, tag: str, value: Any) -> None:
    """Append ``<tag>value</tag>`` unless the value is empty."""
    if value is None:
        return
    text = str(value).strip()
    if not text:
        return
    ElementTree.SubElement(parent, tag).text = text


def render_nfo(details: Dict[str, Any]) -> str:
    """Render a tvshow.nfo or movie.nfo body from a TMDB details payload."""
    is_tv = details.get("mediaType") != "movie"
    root = ElementTree.Element("tvshow" if is_tv else "movie")
    overview = details.get("overview")
    # 播放器 writes both even when they are identical, and shows whichever the
    # skin asks for; an empty element is how it records "no synopsis".
    _child(root, "plot", overview)
    _child(root, "outline", overview)
    # The whole point of scraping here: tell 播放器 this item is ours and it
    # should not go back out to the network to second-guess it.
    _child(root, "lockdata", "true")
    _child(root, "title", details.get("title"))
    _child(root, "originaltitle", details.get("originalTitle"))
    _child(root, "rating", details.get("rating"))
    release_date = str(details.get("releaseDate") or "")
    _child(root, "year", release_date[:4] if len(release_date) >= 4 else None)
    _child(root, "premiered", release_date or None)
    _child(root, "releasedate", release_date or None)
    if not is_tv:
        _child(root, "runtime", details.get("runtime"))
    for genre in details.get("genres") or []:
        _child(root, "genre", genre)
    tmdb_id = details.get("id")
    _child(root, "tmdbid", tmdb_id)
    unique = ElementTree.SubElement(root, "uniqueid")
    unique.set("type", "tmdb")
    unique.text = str(tmdb_id)
    if is_tv:
        # 播放器 reads this to decide where to fetch the episode list from.  The
        # JSON is the literal string 播放器 itself writes, quotes included.
        _child(root, "episodeguide", '{"tmdb":"%s"}' % tmdb_id)
        # -1/-1 marks the series record itself rather than any one episode.
        _child(root, "season", -1)
        _child(root, "episode", -1)
        _child(root, "displayorder", "aired")
    ElementTree.indent(root, space="  ")
    return _XML_DECLARATION + ElementTree.tostring(root, encoding="unicode") + "\n"


def render_season_nfo(details: Dict[str, Any]) -> str:
    """Render a season.nfo body from a TMDB season payload."""
    root = ElementTree.Element("season")
    overview = details.get("overview")
    _child(root, "plot", overview)
    _child(root, "outline", overview)
    _child(root, "lockdata", "true")
    title = details.get("name") or f"第 {details.get('season')} 季"
    _child(root, "title", title)
    air_date = str(details.get("airDate") or "")
    _child(root, "year", air_date[:4] if len(air_date) >= 4 else None)
    _child(root, "sorttitle", title)
    _child(root, "premiered", air_date or None)
    _child(root, "releasedate", air_date or None)
    # No tmdbid or uniqueid here on purpose: 播放器 keys a season off its number
    # under the series, so a season-level id is one more thing that can end up
    # disagreeing with the series record.
    _child(root, "seasonnumber", details.get("season"))
    ElementTree.indent(root, space="  ")
    return _XML_DECLARATION + ElementTree.tostring(root, encoding="unicode") + "\n"


def render_episode_nfo(episode: Dict[str, Any]) -> str:
    """Render an episodedetails body for one episode of a season payload."""
    root = ElementTree.Element("episodedetails")
    overview = episode.get("overview")
    _child(root, "plot", overview)
    _child(root, "outline", overview)
    _child(root, "lockdata", "true")
    title = episode.get("title") or f"第{episode.get('episode')}集"
    _child(root, "title", title)
    _child(root, "rating", episode.get("rating"))
    air_date = str(episode.get("airDate") or "")
    _child(root, "year", air_date[:4] if len(air_date) >= 4 else None)
    _child(root, "sorttitle", title)
    episode_id = episode.get("id")
    if episode_id:
        _child(root, "tmdbid", episode_id)
        unique = ElementTree.SubElement(root, "uniqueid")
        unique.set("type", "tmdb")
        unique.text = str(episode_id)
    _child(root, "episode", episode.get("episode"))
    _child(root, "season", episode.get("season"))
    _child(root, "aired", air_date or None)
    ElementTree.indent(root, space="  ")
    return _XML_DECLARATION + ElementTree.tostring(root, encoding="unicode") + "\n"


class MetadataScraper:
    """Writes tvshow.nfo/movie.nfo plus poster.jpg/fanart.jpg for one folder."""

    def __init__(self, tmdb: Any, image_base_url: str = DEFAULT_IMAGE_BASE_URL, *, writes: Any = None):
        self.tmdb = tmdb
        self.image_base_url = image_base_url.rstrip("/")
        self.writes = writes

    async def _local(self, operation, *args):
        if self.writes is None:
            return await file_io(operation, *args, writes=None)
        writes = self.writes

        def run(own, stop):
            if stop.is_set():
                raise RuntimeError("刮削已取消")
            writer = LocalMediaWrites(own, writes.config, root=writes.root, owner_id=writes.owner_id)
            return operation(*args, writes=writer)

        return await filesystem_work(writes.conn, lambda: None, run)

    @staticmethod
    def _write_nfo(path: Path, content: str, *, writes):
        if writes is not None:
            writes.write_text(path, content)
        else:
            atomic_write_text(path, content)

    @staticmethod
    def _write_artwork(path: Path, payload: bytes, *, writes):
        if writes is not None:
            writes.write_artwork(path, payload)
        else:
            atomic_write_bytes(path, payload)

    async def scrape(
        self,
        tmdb_id: int,
        kind: str,
        media_dir: Path,
        media_root: Path,
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Publish sidecar metadata into ``media_dir``.

        ``force`` re-downloads artwork that is already on disk; without it an
        existing image is left alone, which is what keeps a 30-episode series
        from fetching the same poster 30 times.
        """
        if kind not in {"movie", "tv"}:
            raise ValueError("媒体类型必须为电影或剧集")
        media_dir = self._checked_dir(media_dir, media_root)
        self._check_sidecar_kind(media_dir, kind)
        details = await self.tmdb.media_details(kind, int(tmdb_id))
        if (
            not isinstance(details, dict)
            or details.get("mediaType") != kind
            or type(details.get("id")) is not int
            or details["id"] != int(tmdb_id)
        ):
            raise ValueError("刮削结果与请求的作品身份不一致")
        # 查询期间目录可能已被其他任务更新，写入前再次核对。
        self._check_sidecar_kind(media_dir, kind)
        is_tv = kind == "tv"

        nfo_path = media_dir / ("tvshow.nfo" if is_tv else "movie.nfo")
        content = render_nfo(details)
        nfo_written = force or await file_io(self._differs, nfo_path, content)
        if nfo_written:
            await self._local(self._write_nfo, nfo_path, content)

        images: List[str] = []
        for poster_key, size, filename in (
            ("posterPath", "w780", "poster.jpg"),
            ("backdropPath", "w1280", "fanart.jpg"),
        ):
            remote = details.get(poster_key)
            if not remote:
                continue
            target = media_dir / filename
            if not force and target.exists() and target.stat().st_size > 0:
                continue
            try:
                payload = await self._download(f"{self.image_base_url}/{size}{remote}")
            except Exception as exc:
                # A missing poster is worth a log line, not a failed job: the
                # NFO is already on disk and 播放器 can still identify the item.
                logger.warning(
                    "Downloading %s for TMDB %s failed: %s", filename, tmdb_id, exc
                )
                continue
            await self._local(self._write_artwork, target, payload)
            images.append(filename)

        seasons = (
            await self._scrape_seasons(int(tmdb_id), media_dir, force=force)
            if is_tv
            else []
        )

        return {
            "tmdbId": int(tmdb_id),
            "kind": "tv" if is_tv else "movie",
            "dir": str(media_dir),
            "nfo": nfo_path.name if nfo_written else None,
            "images": images,
            "seasons": seasons,
        }

    async def _scrape_seasons(
        self, tmdb_id: int, media_dir: Path, *, force: bool
    ) -> List[Dict[str, Any]]:
        """Write season.nfo, plus one NFO beside every .strm we put there.

        The episode file is named after the .strm rather than after the TMDB
        title, because that is the pairing 播放器 looks for: `<basename>.nfo`
        next to `<basename>.strm`.
        """
        if not media_dir.is_dir():
            return []
        results: List[Dict[str, Any]] = []
        for season_dir in await file_io(lambda: sorted(item for item in media_dir.iterdir() if item.is_dir())):
            folder = SEASON_FOLDER.match(season_dir.name)
            if not folder:
                continue
            number = int(folder.group(1))
            # Pruning asks TMDB nothing, and a season TMDB cannot describe
            # collects orphans just the same, so it runs before the lookup.
            removed = await self._local(self._prune_orphan_nfo, season_dir)
            try:
                details = await self.tmdb.season_details(tmdb_id, number)
            except Exception as exc:
                # A season TMDB does not carry -- a specials folder, or one that
                # has not been announced yet -- is not a failed scrape.
                logger.warning(
                    "Season %s of TMDB %s is unavailable: %s", number, tmdb_id, exc
                )
                if removed:
                    results.append(
                        {"season": number, "written": [], "removed": removed}
                    )
                continue
            written: List[str] = []
            season_nfo = season_dir / "season.nfo"
            body = render_season_nfo(details)
            if force or await file_io(self._differs, season_nfo, body):
                await self._local(self._write_nfo, season_nfo, body)
                written.append(season_nfo.name)
            episodes = {
                int(item["episode"]): item for item in details.get("episodes") or []
            }
            for strm in await file_io(lambda directory: sorted(directory.glob("*.strm")), season_dir):
                found = EPISODE_IN_NAME.search(strm.name)
                # A file whose name claims a different season than the folder it
                # sits in is not one we can describe with any confidence.
                if not found or int(found.group(1)) != number:
                    continue
                episode = episodes.get(int(found.group(2)))
                if not episode:
                    continue
                target = strm.with_suffix(".nfo")
                content = render_episode_nfo(episode)
                if not force and not await file_io(self._differs, target, content):
                    continue
                await self._local(self._write_nfo, target, content)
                written.append(target.name)
            results.append(
                {"season": number, "written": written, "removed": removed}
            )
        return results

    @staticmethod
    def _prune_orphan_nfo(season_dir: Path, *, writes: Any = None) -> List[str]:
        """Delete the episode sidecars whose .strm is no longer there.

        Replacing an episode with a better copy lands the new file under a new
        name, so the sidecars written for the old name stay behind for good.
        This sweep already walks the folder, so it is the one place that can
        see the pairing is broken.

        Only an exact stem match counts.  "剑来.S01E01-HiveWeb.jpg" belongs to
        "剑来.S01E01-HiveWeb.strm", not to "剑来.S01E01.nfo", and a prefix rule
        would take a live episode's artwork with the dead one's.
        """
        by_stem: Dict[str, List[Path]] = {}
        for item in season_dir.iterdir():
            if item.is_file():
                by_stem.setdefault(item.stem, []).append(item)
        removed: List[str] = []
        nfos = (item for group in by_stem.values() for item in group
                if item.suffix.lower() == ".nfo")
        for nfo in sorted(nfos):
            # season.nfo describes the folder itself, so it never has a
            # companion.  Anything that is neither an NFO nor artwork is one:
            # the .strm, but also a video or a subtitle placed there by hand.
            group = by_stem[nfo.stem]
            if nfo.name == "season.nfo" or any(
                item.suffix.lower() != ".nfo"
                and item.suffix.lower() not in _ARTWORK_SUFFIXES
                for item in group
            ):
                continue
            for stranded in sorted(group):
                try:
                    if stranded.suffix.lower() == ".nfo" and writes is not None:
                        writes.remove(stranded)
                    elif writes is not None:
                        if not writes.remove_artwork(stranded):
                            continue
                    elif not unlink_bound_file(stranded, root=season_dir):
                        continue
                except OSError as exc:
                    logger.warning(
                        "Removing the stranded %s failed: %s", stranded, exc
                    )
                    continue
                logger.info("刮削：删除失效元数据 %s", stranded)
                removed.append(stranded.name)
        return removed

    async def _download(self, url: str) -> bytes:
        # Reuse the TMDB client's transport so artwork follows the same proxy
        # setting as the API calls; the two hosts stand or fall together.
        async with self.tmdb._httpx_client() as client:
            response = await client.get(url, timeout=30.0)
            response.raise_for_status()
        payload = response.content
        if not payload:
            raise ValueError("图片响应为空")
        return payload

    @staticmethod
    def _check_sidecar_kind(media_dir: Path, kind: str) -> None:
        opposite = media_dir / ("tvshow.nfo" if kind == "movie" else "movie.nfo")
        if opposite.exists() or opposite.is_symlink():
            raise ValueError("目录已有不同类型的 NFO，请先核对")

    @staticmethod
    def _checked_dir(media_dir: Path, media_root: Path) -> Path:
        resolved = Path(media_dir).resolve()
        root = Path(media_root).resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError("刮削目标路径越界")
        return resolved

    @staticmethod
    def _differs(path: Path, content: str) -> bool:
        try:
            return path.read_text(encoding="utf-8") != content
        except (OSError, UnicodeDecodeError):
            # 播放器 writes its own NFO owner-only under a different uid, so an
            # unreadable file is the normal case for a folder it scraped and
            # failed on.  Unreadable means "replace it", which is the point.
            return True


async def scrape_many(
    scraper: MetadataScraper,
    targets: List[Dict[str, Any]],
    media_root: Path,
    *,
    force: bool = False,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Scrape a batch, counting outcomes instead of failing on the first error."""
    skipped = errors = removed = 0
    # Which entries actually gained new sidecars, not just how many.  播放器 will
    # not re-read an NFO on its own once it has named an item, so the caller
    # needs the identities to aim a forced refresh at them.
    changed: List[Dict[str, Any]] = []
    total = len(targets)
    for index, target in enumerate(targets, 1):
        try:
            result = await scraper.scrape(
                int(target["tmdbId"]), str(target["kind"]),
                Path(target["dir"]), media_root, force=force,
            )
            seasons = result.get("seasons") or []
            removed += sum(len(season["removed"]) for season in seasons)
            touched = any(
                season["written"] or season["removed"] for season in seasons
            )
            if result["nfo"] or result["images"] or touched:
                changed.append(target)
            else:
                skipped += 1
        except Exception:
            logger.exception("Scraping %s failed", target.get("dir"))
            errors += 1
        if on_progress:
            on_progress(index, total)
        await asyncio.sleep(0)
    return {
        "written": len(changed),
        "changed": changed,
        "skipped": skipped,
        "errors": errors,
        "removed": removed,
        "total": total,
    }

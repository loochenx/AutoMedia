"""Produce the Emby sidecar metadata for a media folder we own.

MediaAuto writes the .strm files, so it also knows exactly which TMDB title
each folder holds — there is no reason to make Emby guess that a second time
over a network path that may not work.  This module renders the NFO and
downloads the artwork next to the .strm, and marks the NFO ``<lockdata>true``
so Emby consumes what we wrote instead of scraping on its own.

The on-disk shape is Emby's own: the same element names, in the same order, as
the files Emby writes when it scrapes successfully.
"""

import asyncio
import logging
import re
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.strm import atomic_write_bytes, atomic_write_text

logger = logging.getLogger("scraper")

DEFAULT_IMAGE_BASE_URL = "https://image.tmdb.org/t/p"

# Emby matches a folder to a TMDB id by this suffix, and AutoOrganizer writes
# it.  Reading it back is what lets a full-library sweep repair folders that
# were created before this feature existed — or by another tool entirely.
TMDB_FOLDER_ID = re.compile(r"\{tmdb-(\d+)\}")

_XML_DECLARATION = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'


def tmdb_id_from_folder(name: str) -> Optional[int]:
    match = TMDB_FOLDER_ID.search(name)
    return int(match.group(1)) if match else None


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
    # Emby writes both even when they are identical, and shows whichever the
    # skin asks for; an empty element is how it records "no synopsis".
    _child(root, "plot", overview)
    _child(root, "outline", overview)
    # The whole point of scraping here: tell Emby this item is ours and it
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
        # Emby reads this to decide where to fetch the episode list from.  The
        # JSON is the literal string Emby itself writes, quotes included.
        _child(root, "episodeguide", '{"tmdb":"%s"}' % tmdb_id)
        # -1/-1 marks the series record itself rather than any one episode.
        _child(root, "season", -1)
        _child(root, "episode", -1)
        _child(root, "displayorder", "aired")
    ElementTree.indent(root, space="  ")
    return _XML_DECLARATION + ElementTree.tostring(root, encoding="unicode") + "\n"


class MetadataScraper:
    """Writes tvshow.nfo/movie.nfo plus poster.jpg/fanart.jpg for one folder."""

    def __init__(self, tmdb: Any, image_base_url: str = DEFAULT_IMAGE_BASE_URL):
        self.tmdb = tmdb
        self.image_base_url = image_base_url.rstrip("/")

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
        media_dir = self._checked_dir(media_dir, media_root)
        details = await self.tmdb.media_details(kind, int(tmdb_id))
        is_tv = details.get("mediaType") != "movie"

        nfo_path = media_dir / ("tvshow.nfo" if is_tv else "movie.nfo")
        content = render_nfo(details)
        nfo_written = force or self._differs(nfo_path, content)
        if nfo_written:
            atomic_write_text(nfo_path, content)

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
                # NFO is already on disk and Emby can still identify the item.
                logger.warning(
                    "Downloading %s for TMDB %s failed: %s", filename, tmdb_id, exc
                )
                continue
            atomic_write_bytes(target, payload)
            images.append(filename)

        return {
            "tmdbId": int(tmdb_id),
            "kind": "tv" if is_tv else "movie",
            "dir": str(media_dir),
            "nfo": nfo_path.name if nfo_written else None,
            "images": images,
        }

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
            # Emby writes its own NFO owner-only under a different uid, so an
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
    written = skipped = errors = 0
    total = len(targets)
    for index, target in enumerate(targets, 1):
        try:
            result = await scraper.scrape(
                int(target["tmdbId"]), str(target["kind"]),
                Path(target["dir"]), media_root, force=force,
            )
            if result["nfo"] or result["images"]:
                written += 1
            else:
                skipped += 1
        except Exception:
            logger.exception("Scraping %s failed", target.get("dir"))
            errors += 1
        if on_progress:
            on_progress(index, total)
        await asyncio.sleep(0)
    return {"written": written, "skipped": skipped, "errors": errors, "total": total}

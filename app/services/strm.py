import os
import re
import uuid
import tempfile
import logging
from typing import List, Dict, Any, Optional, Tuple, Set
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger("strm")

class EpisodeMatch:
    def __init__(self, series: str, season: int, episode: int):
        self.series = series
        self.season = season
        self.episode = episode

    def to_dict(self) -> Dict[str, Any]:
        return {
            "series": self.series,
            "season": self.season,
            "episode": self.episode
        }

class EpisodeParser:
    _s01e01_pattern = re.compile(r"^(?P<series>.+?)[.\s_-]+[sS](?P<s>\d{1,2})[eE](?P<e>\d{1,2})", re.IGNORECASE)
    _chinese_patterns = [
        re.compile(r"(?P<series>.+?)[.\s_-]+第(?P<e>\d{1,4})[集话]", re.IGNORECASE),
        re.compile(r"(?P<series>.+?)[.\s_-]+(?P<e>\d{1,4})\b", re.IGNORECASE)
    ]

    @classmethod
    def parse(cls, name: str) -> Optional[EpisodeMatch]:
        m = cls._s01e01_pattern.match(name)
        if m:
            series_raw = m.group("series")
            series = series_raw.replace(".", " ").replace("_", " ").replace("-", " ").strip().lower()
            try:
                s = int(m.group("s"))
                e = int(m.group("e"))
                return EpisodeMatch(series, s, e)
            except ValueError:
                pass
        return None

    @classmethod
    def parse_chinese(cls, name: str) -> Optional[EpisodeMatch]:
        # Try s01e01 first
        matched = cls.parse(name)
        if matched:
            return matched

        for pattern in cls._chinese_patterns:
            m = pattern.search(name)
            if m:
                try:
                    e = int(m.group("e"))
                    series_raw = m.group("series")
                    series = series_raw.replace(".", " ").replace("_", " ").replace("-", " ").strip().lower()
                    return EpisodeMatch(series, 1, e)
                except ValueError:
                    pass
        return None


class PathReplacer:
    def __init__(self, rules: Optional[List[Dict[str, Any]]] = None):
        self.rules = rules or []

    def apply(self, path: str) -> str:
        current = path
        for rule in self.rules:
            pattern_str = rule.get("pattern")
            replacement = rule.get("replacement", "")
            if not pattern_str:
                continue
            try:
                pattern = re.compile(pattern_str, re.IGNORECASE)
                if pattern.search(current):
                    current = pattern.sub(replacement, current)
                    break # Matches first rule only
            except Exception as e:
                logger.error(f"Invalid regex rule {pattern_str}: {e}")
        return current


class StrmPathResolver:
    def __init__(self, local_root: Path, path_map: List[Dict[str, Any]], replacer: PathReplacer):
        self.local_root = local_root
        self.path_map = path_map
        self.replacer = replacer

    def _get_mapped_emby_path(self, cloud_path: str) -> Optional[str]:
        # Path map entries use cloud-path prefix matching.
        # path_map entries are {"drive_id": str, "rule_id": str, "emby_path": str, "cloud_path": str}
        # Match from cloud_path prefix
        normalized_cloud = cloud_path if cloud_path.startswith("/") else "/" + cloud_path
        for mapping in self.path_map:
            mapped_prefix = mapping.get("cloud_path", "")
            if mapped_prefix and normalized_cloud.startswith(mapped_prefix):
                rel = normalized_cloud[len(mapped_prefix):].lstrip("/")
                emby_base = mapping.get("emby_path", "").rstrip("/")
                return emby_base + "/" + rel
        return None

    def resolve(self, cloud_path: str) -> Path:
        stripped = cloud_path.lstrip("/")
        mapped_emby = self._get_mapped_emby_path(cloud_path)

        if mapped_emby:
            segments = [seg for seg in mapped_emby.lstrip("/").split("/") if seg]
        else:
            segments = [seg for seg in stripped.split("/") if seg]

        # Apply replacer to each segment
        normalized = [self.replacer.apply(seg) for seg in segments if seg]

        path = self.local_root
        for seg in normalized:
            path = path / seg
        return path

    def strm_path(self, cloud_path: str) -> Tuple[Path, Path]:
        resolved = self.resolve(cloud_path)
        strm = resolved.with_suffix(resolved.suffix + ".strm")
        return strm, strm.parent


class StrmGenerator:
    def __init__(self, redirect_base_url: str, output_directory: Path, resolver: StrmPathResolver, mode: str = "incremental"):
        self.redirect_base_url = redirect_base_url
        self.output_directory = output_directory
        self.resolver = resolver
        self.mode = mode # "incremental", "localWalk", "cloudTree"

    def render_template(self, cloud_file: str, pickcode: str, drive_id: Optional[str] = None) -> str:
        # http://127.0.0.1:11580/redirect?path={cloud_file}&pickcode={pick_code}
        suffix = f"&driveId={quote(drive_id)}" if drive_id else ""
        return f"{self.redirect_base_url}/redirect?path={quote(cloud_file)}&pickcode={quote(pickcode or '')}{suffix}"

    async def generate_single(self, cloud_path: str, pickcode: str) -> str:
        """Generates a single .strm file and returns outcome: 'generated', 'skipped', 'failed'."""
        strm_file, parent_dir = self.resolver.strm_path(cloud_path)

        if self.mode == "incremental" and strm_file.exists():
            return "skipped"

        content = self.render_template(cloud_path, pickcode)
        try:
            atomic_write_text(strm_file, content)
            return "generated"
        except Exception as e:
            logger.error(f"Failed to generate STRM for {cloud_path}: {e}")
            return "failed"

    async def generate_local_metadata(self, cloud_path: str, title: str, overview: Optional[str] = None, year: Optional[int] = None, tmdb_id: Optional[int] = None, poster_path: Optional[str] = None):
        """Generates local tvshow.nfo and downloads poster.jpg in the target directory (Scheme B)."""
        strm_file, parent_dir = self.resolver.strm_path(cloud_path)
        show_dir = parent_dir.parent if parent_dir.name.lower().startswith("season") else parent_dir

        nfo_file = show_dir / "tvshow.nfo"
        if not nfo_file.exists():
            nfo_content = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>
<tvshow>
    <title>{title}</title>
    <plot>{overview or ''}</plot>
    <year>{year or ''}</year>
    <uniqueid type="tmdb">{tmdb_id or ''}</uniqueid>
</tvshow>
"""
            try:
                show_dir.mkdir(parents=True, exist_ok=True)
                with open(nfo_file, "w", encoding="utf-8") as f:
                    f.write(nfo_content)
                logger.info(f"Generated local NFO file: {nfo_file}")
            except Exception as e:
                logger.error(f"Failed to generate NFO file for {title}: {e}")

        if poster_path:
            poster_url = poster_path if poster_path.startswith("http") else f"https://image.tmdb.org/t/p/w500{poster_path}"
            poster_file = show_dir / "poster.jpg"
            if not poster_file.exists():
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        r = await client.get(poster_url)
                        if r.status_code == 200:
                            with open(poster_file, "wb") as f:
                                f.write(r.content)
                            logger.info(f"Downloaded local poster image: {poster_file}")
                except Exception as e:
                    logger.error(f"Failed to download poster for {title}: {e}")


def atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    """Durably publish a STRM without exposing a partial file to Emby."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        os.chmod(path, mode)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

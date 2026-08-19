import os
import re
import unicodedata
from typing import Any, Dict

from app.services.pan115 import CloudFile, Pan115Client


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m2ts", ".ts", ".rmvb"}


_INVALID_COMPONENT_RE = re.compile(r"[\\/:*?\"<>|\x00-\x1f]+")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
# The second lookbehind keeps a codec number out of the frame rate.  Names
# this module writes itself read "H.265.60fps", and without it the leftmost
# match wins and reports 265.60fps -- so re-organizing a file corrupted the
# very name organizing had just given it.
_FPS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?<![A-Za-z]\.)(?P<fps>\d{2,3}(?:[.,]\d+)?)\s*fps(?:$|[^a-z0-9])",
    re.I,
)
_AUDIO_RE = re.compile(
    r"(?:^|[._\-\s])(?P<codec>truehd|e[ ._-]?ac[ ._-]?3|ddp|dd\+|ac[ ._-]?3|aac|flac|dts(?:[ ._-]?hd)?)(?:[._\-\s]*(?P<channels>\d(?:[._]\d+)?))?(?:$|[._\-\s])",
    re.I,
)


def _safe_component(value: Any) -> str:
    """Return a filesystem-safe single path component without changing CJK text."""

    # Keep title text readable while replacing only path-invalid characters.
    text = str(value or "").replace("\u200b", "").replace("\ufeff", "")
    text = _INVALID_COMPONENT_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text[:180]


def _year_from(metadata: Dict[str, Any]) -> str:
    for key in ("release_date", "first_air_date", "year"):
        value = str(metadata.get(key) or "")
        match = _YEAR_RE.search(value)
        if match:
            return match.group(0)
    return ""


def _identity_title(task: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    title = _safe_component(metadata.get("title") or task.get("title"))
    if not title:
        raise ValueError("媒体标题无法生成安全目录名")
    year = _year_from(metadata)
    tmdb_id = str(metadata.get("tmdb_id") or task.get("tmdb_id") or "").strip()
    if tmdb_id and not re.fullmatch(r"\d+", tmdb_id):
        tmdb_id = ""
    suffix = f" ({year})" if year else ""
    if tmdb_id:
        suffix += f" {{tmdb-{tmdb_id}}}"
    return f"{title}{suffix}"


def _quality_tokens(source_name: str) -> list[str]:
    """Extract known media attributes in the stable user-facing order."""

    source = unicodedata.normalize("NFKC", os.path.splitext(source_name or "")[0])
    lowered = source.lower()
    tokens: list[str] = []

    if re.search(r"(?:2160p|4k|uhd)", lowered):
        tokens.append("2160p")
    elif re.search(r"1080[pi]?|fhd", lowered):
        tokens.append("1080p")
    elif re.search(r"720[pi]?|(?<!\w)hd(?!\w)", lowered):
        tokens.append("720p")

    if re.search(r"dolby[ ._-]*vision|(?<!\w)dv(?!\w)", lowered):
        tokens.append("DV")
    elif re.search(r"hdr10\+?|hdr[ ._-]*vivid|(?<!\w)hdr(?!\w)", lowered):
        tokens.append("HDR")
    elif re.search(r"(?<!\w)sdr(?!\w)", lowered):
        tokens.append("SDR")

    if re.search(r"(?:x264|avc|h[ ._-]?264)", lowered):
        tokens.append("H.264")
    elif re.search(r"(?:x265|hevc|h[ ._-]?265)", lowered):
        tokens.append("H.265")

    fps = _FPS_RE.search(source)
    if fps:
        tokens.append(f"{fps.group('fps').replace(',', '.')}fps")

    audio = _AUDIO_RE.search(source)
    if audio:
        codec = re.sub(r"[ ._-]", "", audio.group("codec")).lower()
        codec_name = {
            "aac": "AAC",
            "ddp": "DDP",
            "dd+": "DDP",
            "ac3": "AC3",
            "eac3": "EAC3",
            "flac": "FLAC",
            "dts": "DTS",
            "dtshd": "DTS-HD",
            "truehd": "TrueHD",
        }.get(codec, codec.upper())
        channels = audio.group("channels")
        if channels:
            channels = channels.replace("_", ".")
            tokens.append(f"{codec_name} {channels}")
        else:
            tokens.append(codec_name)
    return tokens


class MediaNaming:
    """Build deterministic cloud folders and filenames for one pipeline task."""

    @classmethod
    def build(cls, cloud_file: CloudFile, task: Dict[str, Any], category: str, target_dir: str, metadata: Dict[str, Any] | None = None) -> Dict[str, str]:
        values = {**task, **(metadata or {})}
        identity = _identity_title(task, values)
        base = "/" + (target_dir or "/Media").strip("/")
        safe_category = category if category in {"电影", "剧集", "动漫", "综艺"} else "剧集"
        extension = os.path.splitext(cloud_file.name)[1].lower()
        if extension not in VIDEO_EXTENSIONS:
            raise ValueError("任务文件不是支持的视频格式")

        target_folder = f"{base}/{safe_category}/{identity}"
        parts = [_safe_component(values.get("title") or task.get("title"))]
        year = _year_from(values)
        if year:
            parts.append(year)
        if task.get("media_kind") != "movie":
            season = int(task["season"])
            episode = int(task["episode"])
            target_folder += f"/Season {season}"
            parts.extend([f"S{season:02d}E{episode:02d}", f"第{episode}集"])
        parts.extend(_quality_tokens(cloud_file.name))
        new_name = ".".join(part for part in parts if part) + extension
        return {
            "targetFolder": target_folder,
            "fileName": new_name,
            "cloudPath": f"{target_folder}/{new_name}",
        }


class AutoOrganizer:
    """Task-scoped organizer. It never performs a recursive whole-drive scan."""

    async def organize_task_file(
        self,
        drive_client: Pan115Client,
        cloud_file: CloudFile,
        task: Dict[str, Any],
        category: str,
        target_dir: str = "/Media",
        metadata: Dict[str, Any] | None = None,
    ) -> Dict[str, str]:
        naming = MediaNaming.build(cloud_file, task, category, target_dir, metadata)
        target_folder = naming["targetFolder"]
        new_name = naming["fileName"]

        target_cid = await drive_client.ensure_dir_id(target_folder)
        # The directory client only creates a path after an explicit
        # not-found response.  A malformed or unconfirmed lookup propagates
        # here and can never be mistaken for a missing directory.
        target_items = await drive_client.list(target_folder)
        conflict = next((item for item in target_items if item.name == new_name), None)
        if conflict:
            if conflict.id != cloud_file.id:
                raise FileExistsError(f"目标文件已存在：{target_folder}/{new_name}")
            # A previous attempt already completed both rename and move.
            drive_client.invalidate_directory_cache(target_cid)
            return {
                "cloudPath": f"{target_folder}/{new_name}",
                "fileName": new_name,
                "targetFolder": target_folder,
            }

        if cloud_file.name != new_name:
            await drive_client.rename_file(cloud_file.id, new_name)

        # A rename or a concurrent task must not allow us to blindly overwrite
        # the intended destination.  This is a single target-directory check,
        # never a recursive cloud-drive scan.
        drive_client.invalidate_directory_cache(target_cid)
        target_items = await drive_client.list(target_folder)
        conflict = next((item for item in target_items if item.name == new_name), None)
        if conflict:
            if conflict.id != cloud_file.id:
                raise FileExistsError(f"目标文件已存在：{target_folder}/{new_name}")
            return {
                "cloudPath": f"{target_folder}/{new_name}",
                "fileName": new_name,
                "targetFolder": target_folder,
            }

        await drive_client.move_file_id(cloud_file.id, target_cid)
        # A following task must observe this move immediately when checking
        # for target-name conflicts, rather than reusing a pre-move listing.
        drive_client.invalidate_directory_cache(target_cid)
        if hasattr(drive_client, "invalidate_directory_path_cache"):
            drive_client.invalidate_directory_path_cache(target_folder)
        return {
            "cloudPath": f"{target_folder}/{new_name}",
            "fileName": new_name,
            "targetFolder": target_folder,
        }

import os
import re
from typing import Any, Dict

from app.services.pan115 import CloudFile, Pan115Client


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m2ts", ".ts", ".rmvb"}


class AutoOrganizer:
    """Task-scoped organizer. It never performs a recursive whole-drive scan."""

    async def organize_task_file(
        self,
        drive_client: Pan115Client,
        cloud_file: CloudFile,
        task: Dict[str, Any],
        category: str,
        target_dir: str = "/Media",
    ) -> Dict[str, str]:
        safe_title = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", " ", task["title"]).strip().rstrip(".")
        if not safe_title:
            raise ValueError("媒体标题无法生成安全目录名")
        safe_category = category if category in {"电影", "剧集", "动漫", "综艺"} else "剧集"
        base = "/" + (target_dir or "/Media").strip("/")
        extension = os.path.splitext(cloud_file.name)[1].lower()
        if extension not in VIDEO_EXTENSIONS:
            raise ValueError("任务文件不是支持的视频格式")
        if task["media_kind"] == "movie":
            target_folder = f"{base}/{safe_category}/{safe_title}"
            new_name = f"{safe_title}{extension}"
        else:
            season = int(task["season"])
            episode = int(task["episode"])
            target_folder = f"{base}/{safe_category}/{safe_title}/Season {season:02d}"
            new_name = f"{safe_title} - S{season:02d}E{episode:02d}{extension}"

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

"""Rebuild a truncated receive manifest from the provider's exact output."""

from __future__ import annotations

from collections import deque
import json
from pathlib import PurePosixPath
from typing import Any, Protocol

from app.services.episode_identity.files import MAX_FILE_OBSERVATION_BYTES, MAX_ORIGINAL_FILES
from app.services.pan115 import CloudFile, OfflineTaskOutput


class RecoveryDrive(Protocol):
    async def list_bound_directory(self, path: str, directory_id: str, *, max_items: int) -> list[CloudFile]: ...
    async def offline_task_output(self, task_id: str, target_id: str, submitted_at: str) -> OfflineTaskOutput: ...

    async def list(self, path: str, *, strict: bool = False, fresh: bool = False,
                   max_items: int | None = None) -> list[CloudFile]: ...


async def _output_files(
    client: RecoveryDrive, target: str, target_id: str, output: OfflineTaskOutput,
) -> list[dict[str, Any]]:
    root = PurePosixPath(target)
    if not root.is_absolute() or str(root) != target or target == "/" or ".." in root.parts:
        raise ValueError("原转存目录无效")
    rows = await client.list_bound_directory(target, target_id, max_items=20001)
    if len(rows) > 20000:
        raise ValueError("原转存目标目录超过核对范围，请先核对原下载产物")
    matches = [item for item in rows if item.id == output.file_id]
    if len(matches) != 1:
        raise ValueError("原下载产物已不存在或位置已变化")
    queue = deque([(root, target_id, matches[0])])
    seen = {target_id}
    paths = {root}
    files: list[dict[str, Any]] = []
    directories = 0
    while queue:
        parent, parent_id, item = queue.popleft()
        path = PurePosixPath(item.path)
        if (str(path) != item.path or path.parent != parent or path.name != item.name
                or item.parent_id != parent_id or ".." in path.parts or "\\" in item.path
                or item.id in seen or path in paths):
            raise ValueError("原下载产物目录或文件归属已变化")
        seen.add(item.id)
        paths.add(path)
        if item.is_directory:
            directories += 1
            if directories > 32:
                raise ValueError("原下载产物目录超过核对范围，清单仍不完整")
            remaining = MAX_ORIGINAL_FILES - len(seen) - len(queue)
            children = await client.list_bound_directory(item.path, item.id, max_items=remaining + 1)
            if len(children) > remaining:
                raise ValueError("原下载产物文件超过核对范围，清单仍不完整")
            queue.extend((path, item.id, child) for child in children)
        else:
            files.append({"id": item.id, "name": item.name, "path": item.path,
                          "size": item.size, "pickcode": item.pickcode})
    if sum(item["size"] for item in files) != output.size:
        raise ValueError("文件清单总大小与原下载记录不一致，需继续核对")
    if len(json.dumps(files, ensure_ascii=False).encode()) > MAX_FILE_OBSERVATION_BYTES:
        raise ValueError("原下载产物文件超过核对范围，清单仍不完整")
    return sorted(files, key=lambda item: item["path"])


async def verify_completed_manifest(client: RecoveryDrive, transfer: dict) -> tuple[OfflineTaskOutput, list[dict]]:
    target_id = transfer["provider_target_cid"]
    request = (transfer["provider_receive_id"], target_id, transfer["submitted_at"])
    try:
        output = await client.offline_task_output(*request)
        files = await _output_files(client, transfer["target_dir"], target_id, output)
        # Directory listings do not provide a snapshot token. Re-read the
        # scoped output and original receipt before treating absence as evidence.
        again = await _output_files(client, transfer["target_dir"], target_id, output)
        if files != again or await client.offline_task_output(*request) != output:
            raise ValueError("核对期间原下载记录或文件清单已变化，请重新核对")
    except FileNotFoundError:
        raise ValueError("原转存目录已不存在，请核对原下载记录") from None
    return output, files

"""StrmJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from typing import Callable, TYPE_CHECKING
from app.config import AppConfig
from app.services.pan115 import Pan115Client
from app.services.temp_import import TempPan115Client
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
from copy import deepcopy
from contextlib import suppress
import asyncio
from pathlib import Path
from typing import Any, Dict

from app.db import StrmOrphanRepo
from app.services.local_media import LocalMediaWrites
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.file_work import filesystem_work
from .inventory_context import validate_inventory_context
from app.services.strm import (
    build_strm_url,
    is_loopback_base_url,
    parse_redirect_url,
)
from app.services.strm_plan import (
    APPLY_SAFE,
    APPLY_TAKEOVER,
    build_plan,
    bounded_strm_files,
    walk_cloud,
)

from .constants import (
    _json,
    logger,
)


@dataclass(frozen=True)
class StrmJobsDependencies:
    local_writes: LocalMediaWrites
    checkpoint: Callable[[str], None]
    config: AppConfig
    conn: sqlite3.Connection
    default_drive: Callable[[], tuple[dict, Pan115Client]]
    enqueue_scan: Callable[..., dict]
    jobs: JobStore
    retry_task: Callable[[str], dict]
    task_title: Callable[[dict], str]
    temp_drive: Callable[[], tuple[dict, TempPan115Client]]


class StrmJobs:
    def __init__(self, dependencies: StrmJobsDependencies):
        self.dependencies = dependencies

    def _queue_inventory_scan(self, job: Dict[str, Any]) -> None:
        root_id = self.dependencies.local_writes.root_id
        if root_id:
            dirty = self.dependencies.conn.execute(
                """SELECT 1 FROM asset_root r LEFT JOIN asset_scan s ON s.id=r.published_scan_id
                   WHERE r.id=? AND (r.change_seq>COALESCE(s.base_change_seq,0)
                     OR EXISTS (SELECT 1 FROM local_mutation_intent m
                         WHERE m.root_id=r.id AND m.state='prepared'))""", (root_id,),
            ).fetchone()
            if not dirty:
                return
            with suppress(ValueError):
                result = self.dependencies.enqueue_scan(root_id, "strm_maintenance")
                self.dependencies.jobs.relate(job["id"], "job_run", result["jobId"],
                                              "related", "刷新本地库存")

    async def batch_retry(self, job: Dict[str, Any]) -> None:
        task_ids = list(_json(job["metadata_json"]).get("taskIds") or [])
        total = len(task_ids)
        errors = 0
        for index, task_id in enumerate(task_ids, 1):
            self.dependencies.checkpoint(job["id"])
            try:
                task = self.dependencies.retry_task(task_id)
                self.dependencies.jobs.relate(
                    job["id"], "pipeline_task", task_id, "related",
                    self.dependencies.task_title(task),
                )
            except (KeyError, ValueError):
                errors += 1
            self.dependencies.jobs.progress(
                job["id"], "retry", f"已处理 {index}/{total} 个媒体任务",
                index, total,
            )
        if errors:
            raise RuntimeError(f"{errors} 个媒体任务无法重试")

    async def strm_rebuild(self, job: Dict[str, Any]) -> None:
        """Re-point every .strm this service wrote at the current address.

        Changing the redirect address does not touch files already on disk, and
        the signature added to the URL means older files stop resolving until
        they are rewritten.  Both are fixed by the same sweep.
        """
        config = deepcopy(self.dependencies.config)
        base_url = str(getattr(config, "redirectBaseURL", "") or "").strip()
        if not base_url:
            raise RuntimeError("请先在配置中心填写公开重定向地址")
        if is_loopback_base_url(base_url):
            raise RuntimeError("公开重定向地址是本机回环地址，播放器无法访问")
        root = Path(str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")

        frozen = self.dependencies.local_writes.root
        config = deepcopy(config)

        def rebuild(conn, stop):
            writes = LocalMediaWrites(conn, config, root=frozen, owner_id=job["id"])
            files = bounded_strm_files(root, cancel_check=stop.is_set)
            rewritten = skipped = foreign = errors = 0
            with RootReader(root.absolute(), cancel_check=stop.is_set) as reader:
                for path in files:
                    if stop.is_set():
                        raise CatalogReadError("scan_cancelled")
                    try:
                        observed = reader.read(path.relative_to(root).as_posix(), 65536)
                        current = observed.data.decode("utf-8")
                        params = parse_redirect_url(current)
                        if params is None:
                            foreign += 1
                        else:
                            content = build_strm_url(base_url, *params)
                            if content == current.strip():
                                skipped += 1
                            else:
                                writes.write_text(path, content, expected=observed)
                                rewritten += 1
                    except (OSError, UnicodeDecodeError, ValueError):
                        logger.exception("Rebuilding STRM %s failed", path)
                        errors += 1
            return len(files), rewritten, skipped, foreign, errors

        try:
            total, rewritten, skipped, foreign, errors = await filesystem_work(
                self.dependencies.conn, lambda: self.dependencies.checkpoint(job["id"]), rebuild,
            )
        finally:
            self._queue_inventory_scan(job)
        self.dependencies.jobs.progress(job["id"], "strm",
            f"重建 {rewritten} 个，一致 {skipped} 个，外部 {foreign} 个，失败 {errors} 个", total, total)
        if errors:
            raise RuntimeError(f"{errors} 个 STRM 文件重建失败")

    async def strm_generate(self, job: Dict[str, Any]) -> None:
        """Diff the whole local STRM tree against the 115 media folder.

        `strm_rebuild` can only ever fix files that already exist: it reads
        each one, re-signs what it finds and writes it back.  Anything the
        local tree never had, or has under a stale path, is invisible to it.
        The cloud folder knows all of that, and carries the pickcodes a STRM
        URL is built from, so it — not the database, not the disk — is the
        source a full rebuild has to start from.

        In ``preview`` this writes nothing to the media tree and records what it
        found, so the numbers can be looked at before anything acts on them.
        The write modes act on that same plan, rebuilt from a fresh walk — a
        stored plan says what was true when it ran, not what is true now.
        """
        config = deepcopy(self.dependencies.config)
        expected_context = _json(job["metadata_json"]).get("inventoryContext")
        validate_inventory_context(expected_context, config, self.dependencies.local_writes.root)
        base_url = str(getattr(config, "redirectBaseURL", "") or "").strip()
        if not base_url:
            raise RuntimeError("请先在配置中心填写公开重定向地址")
        if is_loopback_base_url(base_url):
            raise RuntimeError("公开重定向地址是本机回环地址，播放器无法访问")
        root = Path(str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")
        target_dir = str(getattr(config, "targetDir", "") or "").strip()
        if not target_dir:
            raise RuntimeError("请先在配置中心填写云端媒体目录")

        mode = str(job.get("mode") or "preview")
        scope = str(_json(job["metadata_json"]).get("subpath") or "").strip("/")
        drive, client = (
            self.dependencies.temp_drive() if job.get("source") in {"temp_organize", "temp_import"}
            else self.dependencies.default_drive()
        )
        validate_inventory_context(expected_context, config, self.dependencies.local_writes.root,
                                   drive_id=drive["id"])
        self.dependencies.jobs.bind_inventory_drive(job["id"], drive["id"])
        target_root = "/" + target_dir.strip("/")
        walk_root = f"{target_root}/{scope}" if scope else target_root
        self.dependencies.jobs.progress(job["id"], "strm", f"正在遍历 {walk_root}", 0, 1)

        async def on_directory(visited: int, path: str) -> None:
            self.dependencies.checkpoint(job["id"])
            if visited % 5 == 0:
                self.dependencies.jobs.progress(
                    job["id"], "strm", f"已遍历 {visited} 个云端目录", visited, visited + 1,
                )
            await asyncio.sleep(0)

        cloud_files = await walk_cloud(client, walk_root, on_directory=on_directory)
        if not cloud_files:
            # An empty answer here would mark the whole local tree as orphaned
            # and, in a write mode, hand every file to the takeover pile.  A
            # media folder is never legitimately empty, so stop instead.
            raise RuntimeError(f"{walk_root} 下没有找到任何视频文件，已中止")

        plan = await filesystem_work(
            self.dependencies.conn, lambda: self.dependencies.checkpoint(job["id"]),
            lambda _conn, stop: build_plan(
                cloud_files, target_root=target_root, local_root=root,
                base_url=base_url, drive_id=drive["id"],
                orphan_root=(root / scope) if scope else None, cancel_check=stop.is_set,
            ),
        )
        if not scope:
            # A scoped run saw one folder; letting it replace the snapshot would
            # drop every orphan outside that folder from the cleanup list.
            StrmOrphanRepo(self.dependencies.conn).replace_all(job["id"], plan.orphans)

        counts = plan.counts()
        summary = (
            f"云端 {len(cloud_files)} 个视频："
            f"一致 {counts['identical']} 个，"
            f"需更新 {counts['rewrite']} 个，"
            f"待接管 {counts['takeover']} 个，"
            f"缺失 {counts['create']} 个；"
            f"本地孤儿 {counts['orphan']} 个"
        )
        if counts["conflict"]:
            summary += f"，同名冲突 {counts['conflict']} 个"
        if plan.skipped_episode_mismatch:
            summary += f"，与单集目录编号不符或集号不明，跳过 {plan.skipped_episode_mismatch} 个"
        if plan.skipped_no_pickcode:
            summary += f"，无 pickcode 跳过 {plan.skipped_no_pickcode} 个"
        if scope:
            summary = f"{walk_root}：{summary}"
        total = len(plan.entries)
        if mode == "preview":
            self.dependencies.jobs.progress(job["id"], "strm", summary, total, total)
            return

        allowed = APPLY_TAKEOVER if mode == "takeover" else APPLY_SAFE
        todo = [entry for entry in plan.entries if entry.action in allowed]
        written = failed = 0
        self.dependencies.jobs.progress(
            job["id"], "strm", f"{summary}；开始写入 {len(todo)} 个", 0, len(todo),
        )
        frozen = self.dependencies.local_writes.root

        def apply(conn, stop):
            writes = LocalMediaWrites(conn, config, root=frozen, owner_id=job["id"])
            written = failed = 0
            for entry in todo:
                if stop.is_set():
                    raise CatalogReadError("scan_cancelled")
                try:
                    writes.write_text(entry.local_path, entry.content, expected=entry.expected)
                    written += 1
                except (OSError, ValueError):
                    logger.exception("Writing STRM %s failed", entry.local_path)
                    failed += 1
            return written, failed

        try:
            written, failed = await filesystem_work(
                self.dependencies.conn, lambda: self.dependencies.checkpoint(job["id"]), apply,
            )
        finally:
            self._queue_inventory_scan(job)
        summary += f"；本次写入 {written} 个"
        if failed:
            summary += f"，失败 {failed} 个"
        self.dependencies.jobs.progress(job["id"], "strm", summary, len(todo), len(todo))
        if failed:
            raise RuntimeError(f"{failed} 个 STRM 文件写入失败")

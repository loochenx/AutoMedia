"""MetadataJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
from datetime import timedelta
from typing import Callable, TYPE_CHECKING
from app.config import AppConfig
from app.services.library_inventory import LibraryInventory
from app.services.tmdb import TMDBClient
from app.job_center.store import JobStore
if TYPE_CHECKING:
    from app.job_center.asset_jobs import AssetCatalogJobs


from dataclasses import dataclass
import asyncio
from pathlib import Path
from typing import Any, Dict, List, Sequence

from app.services.local_media import LocalMediaWrites
from app.services.scraper import (
    MetadataScraper,
    scrape_many,
)

from .inventory_context import validate_inventory_context

from .constants import (
    _json,
    logger,
)


@dataclass(frozen=True)
class MetadataJobsDependencies:
    catalog_jobs: AssetCatalogJobs
    writes: LocalMediaWrites
    checkpoint: Callable[[str], None]
    config: AppConfig
    inventory: LibraryInventory
    jobs: JobStore
    series_status_max_age: timedelta
    tmdb: TMDBClient | None


class MetadataJobs:
    def __init__(self, dependencies: MetadataJobsDependencies):
        self.dependencies = dependencies

    async def series_status(self, job: Dict[str, Any]) -> None:
        """把媒体库里每部剧的 TMDB 播出状态读回来。

        媒体库的完整度只对订阅中的剧算得出来——没有订阅就没人替它数集数。可货架
        上大多数剧并没有订阅，于是它们全挤在同一个「已入库」上。「这部剧播完没
        有」是另一个问题，TMDB 答得了，而且对订阅与否一视同仁，所以这里按 播放器
        快照取全量剧集，不看订阅。

        单部失败只记一笔继续走：一部剧在 TMDB 上查不到，不该让另外二十几部的状
        态跟着过期。一部都没成功才算这次作业失败——那通常意味着 TMDB 根本不通。
        """
        tmdb = self.dependencies.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        snapshots = self.dependencies.inventory
        targets = snapshots.series_status_refresh_targets(self.dependencies.series_status_max_age)
        total = len(targets)
        self.dependencies.jobs.progress(
            job["id"], "fetch", f"{total} 部剧集待更新播出状态", 0, total or 1,
        )
        updated = 0
        errors = 0
        for index, target in enumerate(targets, 1):
            self.dependencies.checkpoint(job["id"])
            try:
                details = await tmdb.media_details("tv", target["tmdbId"])
                snapshots.record_series_status(
                    target["tmdbId"], details.get("status"),
                )
                updated += 1
            except Exception:
                logger.exception(
                    "Reading TMDB airing status for %s failed", target["tmdbId"],
                )
                errors += 1
            self.dependencies.jobs.progress(
                job["id"], "fetch", f"已读取 {target['title']}", index, total,
            )
            await asyncio.sleep(0)
        done = f"更新 {updated} 部剧集的播出状态"
        if errors:
            done += f"，{errors} 部读取失败"
        self.dependencies.jobs.progress(job["id"], "fetch", done, total, total or 1)
        if errors and not updated:
            raise RuntimeError(f"{errors} 部剧集的播出状态都没读回来")

    async def metadata_scrape(self, job: Dict[str, Any]) -> None:
        """Write the 播放器 sidecar metadata for one folder, or for every folder.

        播放器 only scrapes an item once; when that first attempt misses, nothing
        ever retries it and the item stays blank forever.  Producing the NFO
        and artwork ourselves — from the TMDB id we already matched during
        ingest — removes that one-shot dependency entirely.
        """
        config = self.dependencies.config
        tmdb = self.dependencies.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        writes = LocalMediaWrites(self.dependencies.writes.conn, config,
                                  root=self.dependencies.writes.root, owner_id=job["id"])
        root = Path(writes.root["path"] if writes.root else str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")

        metadata = _json(job["metadata_json"])
        validate_inventory_context(metadata.get("inventoryContext"), config, writes.root)
        force = bool(metadata.get("force"))
        if metadata.get("tmdbId") is not None:
            tmdb_id = int(metadata["tmdbId"])
            media_dir = str(metadata.get("dir") or "")
            if media_dir:
                targets = [{
                    "tmdbId": tmdb_id,
                    "kind": str(metadata.get("kind") or "tv"),
                    "dir": media_dir,
                }]
            else:
                # A re-scrape asked for from the library page knows the TMDB id
                # but not the path; the folder name carries the id, so the same
                # scan that drives the sweep resolves it.
                targets = [
                    item for item in self.scrape_targets(root)
                    if item["tmdbId"] == tmdb_id
                ]
                if not targets:
                    raise RuntimeError("媒体库本地目录中没有该 TMDB 条目")
        else:
            targets = self.scrape_targets(root)

        total = len(targets)
        self.dependencies.jobs.progress(
            job["id"], "metadata", f"共 {total} 个条目待刮削", 0, total,
        )

        def report(index: int, _total: int) -> None:
            if index % 10 == 0 or index == total:
                self.dependencies.jobs.progress(
                    job["id"], "metadata", f"已刮削 {index}/{total} 个条目", index, total,
                )

        # _checkpoint honours a cancel request; call it once up front because
        # scrape_many owns the loop and must not import job-center internals.
        self.dependencies.checkpoint(job["id"])
        summary = await scrape_many(
            MetadataScraper(tmdb, writes=writes), targets, root, force=force, on_progress=report,
        )
        await self.refresh_after_scrape(
            summary["changed"], targets, force=force,
        )
        done = f"更新 {summary['written']} 个，跳过 {summary['skipped']} 个"
        # Say it only when it happened: a clean library would otherwise read
        # "清理 0 个" on every sweep.
        if summary["removed"]:
            done += f"，清理失效元数据 {summary['removed']} 个"
        self.dependencies.jobs.progress(job["id"], "metadata", done, total, total)
        if summary["errors"]:
            raise RuntimeError(f"{summary['errors']} 个条目刮削失败")

    async def refresh_after_scrape(self, changed: Sequence[Dict[str, Any]] = (), handled: Sequence[Dict[str, Any]] = (), *, force: bool = False) -> None:
        root_id = self.dependencies.writes.root_id
        if root_id and (changed or force):
            self.dependencies.catalog_jobs.enqueue_scan(root_id, "metadata")


    def scrape_targets(self, root: Path) -> List[Dict[str, Any]]:
        return self.dependencies.inventory.scrape_targets()

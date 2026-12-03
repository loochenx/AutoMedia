"""TempOrganizeJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
import re
from typing import Callable, TYPE_CHECKING
from app.config import AppConfig
from app.db import SubscriptionRepo
from app.pipeline_store import PipelineStore
from app.services.temp_import import TempPan115Client
from app.services.organizer import AutoOrganizer
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
from copy import deepcopy
import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.application.delivery_reservation import TRANSFER_RECONCILIATION_CODES
from app.domain import (
    SETTLED_STATE_SQL,
    CandidateMatcher,
    EpisodeFileMatcher,
    TaskState,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
)
from app.services.organizer import (
    VIDEO_EXTENSIONS,
    decision_lines,
    identity_title,
    is_movie_extra,
)
from app.services.scraper import (
    tmdb_id_from_folder,
)
from app.services.strm_plan import (
    walk_cloud_entries,
)

from app.services.local_media import LocalMediaWrites
from app.file_work import filesystem_work
from .inventory_context import freeze_inventory_context

from .constants import (
    _CancelledAtCheckpoint,
    _json,
    logger,
)


@dataclass(frozen=True)
class TempOrganizeJobsDependencies:
    category: Callable[[dict], str]
    local_writes: LocalMediaWrites
    checkpoint: Callable[[str], None]
    config: AppConfig
    conn: sqlite3.Connection
    enqueue_scan: Callable[..., dict]
    enqueue_metadata_scrape: Callable[..., dict]
    enqueue_strm_generate: Callable[..., dict]
    jobs: JobStore
    organizer: AutoOrganizer
    season_dir_re: re.Pattern[str]
    subscriptions: SubscriptionRepo
    task_store: PipelineStore
    temp_cleanup_max_depth: int
    temp_cleanup_max_directories: int
    temp_drive: Callable[[], tuple[dict, TempPan115Client]]
    temp_organize_max_writes: int
    temp_organize_report_limit: int
    temp_sidecar_extensions: frozenset[str]
    titles: Callable[[dict], list[str]]


class TempOrganizeJobs:
    def __init__(self, dependencies: TempOrganizeJobsDependencies):
        self.dependencies = dependencies

    def temp_reserved(self, drive_id: str) -> Tuple[Set[str], Set[str]]:
        """Keep incoming transfers, their recovery evidence and claimed files."""
        conn = self.dependencies.conn
        codes = tuple(sorted(TRANSFER_RECONCILIATION_CODES))
        marks = ",".join("?" for _ in codes)
        transfers = conn.execute(
            f"""SELECT transfer.state, transfer.target_dir, transfer.discovered_files_json,
                       transfer.submit_result_json
                FROM transfer_job transfer
                WHERE transfer.drive_id=? AND (
                    transfer.state NOT IN ('completed','failed','cancelled') OR EXISTS (
                        SELECT 1 FROM transfer_job_task link
                        JOIN pipeline_task task ON task.id=link.task_id
                        WHERE link.transfer_job_id=transfer.id
                          AND task.transfer_job_id=transfer.id AND (
                            (transfer.state='failed' AND task.state NOT IN {SETTLED_STATE_SQL}
                             AND (transfer.failure_code IN ({marks}) OR task.failure_code IN ({marks})))
                            OR
                            (transfer.state='completed' AND (
                                (task.state='failed' AND task.failure_code IN ('file_not_matched','file_identity_unconfirmed','file_target_conflict'))
                                OR task.state IN ('pending_search','searching','waiting_resource',
                                                  'awaiting_selection','pending_transfer','transferring')
                            ))
                          )
                    )
                )""",
            (drive_id, *codes, *codes),
        )
        directories = set()
        file_ids = {
            str(row["cloud_file_id"])
            for row in conn.execute(
                f"""SELECT DISTINCT cloud_file_id FROM pipeline_task
                    WHERE cloud_file_id IS NOT NULL
                      AND (cloud_drive_id=? OR cloud_drive_id IS NULL)
                      AND state NOT IN {SETTLED_STATE_SQL}""",
                (drive_id,),
            )
            if row["cloud_file_id"]
        }
        for transfer in transfers:
            directory = str(transfer["target_dir"] or "").rstrip("/")
            if transfer["state"] == "completed" and not _json(transfer["submit_result_json"]).get("snapshotTruncated"):
                try:
                    files = json.loads(transfer["discovered_files_json"] or "[]")
                except (TypeError, ValueError):
                    files = []
                discovered_ids = {
                    str(file["id"]) for file in files
                    if isinstance(file, dict) and file.get("id")
                } if isinstance(files, list) else set()
                if discovered_ids:
                    file_ids.update(discovered_ids)
                    continue
            if directory:
                directories.add(directory)
        return directories, file_ids

    @staticmethod
    def _reserved_path(path: str, directories: Set[str]) -> bool:
        return path in directories or any(path.startswith(directory + "/") for directory in directories)

    def temp_claim(
        self, name: str, subscriptions: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """这个文件自己的名字说它属于哪个订阅——说不清就回 None。

        所在目录故意不算数。线上「遮天 (2023) {tmdb-224839}」这个我们自己按订阅
        命名的接收目录里，就躺着一集《一念永恆》：按目录认领会把它整理成遮天的
        同集，然后把真正的那一集当成画质较差的一份删掉。文件不肯说自己是谁，就
        让它留在原地并写进报告，代价只是人工看一眼。

        名字里写着 ``{tmdb-ID}`` 时以 ID 为准：它比标题更明确，也是我们自己整理
        过的文件唯一还带着的身份。
        """

        declared = tmdb_id_from_folder(name)
        claimed: Dict[int, Dict[str, Any]] = {}
        for subscription in subscriptions:
            raw = subscription.get("tmdb_id")
            if raw is None:
                continue
            tmdb_id = int(raw)
            if declared is not None:
                if tmdb_id != declared:
                    continue
            elif not CandidateMatcher.title_matched(
                name, self.dependencies.titles(subscription)
            ):
                continue
            claimed.setdefault(tmdb_id, subscription)
        # 两部剧都认，等于谁都没认出来。
        return next(iter(claimed.values())) if len(claimed) == 1 else None

    def temp_repoint_tasks(
        self,
        tmdb_id: int,
        removed: Sequence[str],
        winner_path: str,
        winner_file_id: Optional[str],
        winner_pickcode: Optional[str],
        detail: str,
        *,
        dry_run: bool = False,
        config: AppConfig | None = None,
    ) -> int:
        """把指着已删文件的任务改指到留下来的那一份。

        去重删掉的是媒体库里的文件，而某个已完成的任务正指着它——不改的话，任务
        卡片上的路径、STRM 和本地库存三者立刻对不上，而且没有任何地方会再纠正。

        终态任务本来就不该再流转，所以这里走同态转换：``transition`` 的守卫只拦
        「换一个状态」，同一个状态原地改字段是合法的，还能顺带留下一条事件说明
        文件为什么换了。
        """

        gone = {str(path) for path in removed}
        if not gone:
            return 0
        config = config if config is not None else self.dependencies.config
        target_root = "/" + str(config.targetDir or "").strip("/")
        fields: Dict[str, Any] = {"cloud_path": winner_path}
        if winner_file_id:
            fields["cloud_file_id"] = winner_file_id
        if winner_pickcode:
            fields["pickcode"] = winner_pickcode
        if winner_path.startswith(target_root + "/"):
            relative = winner_path[len(target_root):].lstrip("/")
            fields["local_strm_path"] = str(
                (Path(str(config.localMediaRoot)) / relative).with_suffix(".strm")
            )
        repointed = 0
        for task in self.dependencies.task_store.tasks_for_media(tmdb_id):
            if str(task.get("cloud_path") or "") not in gone:
                continue
            if not dry_run:
                self.dependencies.task_store.transition(
                    task["id"], TaskState(task["state"]), "organize", detail, dict(fields),
                )
            repointed += 1
        return repointed

    async def temp_organize(self, job: Dict[str, Any]) -> None:
        """把 115 临时目录里剩下的东西整理掉，最后再删空文件夹。

        整包分享是这里所有遗留物的来源：一个包收进来三十个文件，只有被任务挑中
        的那一个走完了整理，其余的没有任何人再看它们一眼。线上因此攒下 295GB
        文件和零个空目录——原来只删空目录的清理等于空跑。

        五步：盘点整棵树；跳过还有主的；按文件名认领订阅与集号；能认出来的交给
        整理去比一比（残留更好就顶替入库，不占优就删掉，库里缺就补进去），认不
        出的视频和字幕留下并报告，其余杂项进回收站；最后扫掉空目录。

        删除走的是 115 自己的回收站，判断错了还能整体还原。

        ``mode == "preview"`` 是预演：认领、集号、去重判定原样跑一遍，但一个
        字节都不写——不删、不改名、不搬、不建目录、不改任务、不排后续作业。
        判定用的是同一段代码（``organize_task_file(dry_run=True)``），所以预演
        报的和执行做的不会是两回事。
        """

        config = deepcopy(self.dependencies.config)
        local_writes = LocalMediaWrites(self.dependencies.conn, config,
                                       root=self.dependencies.local_writes.root, owner_id=job["id"])
        # 预览与执行共用一个 kind，靠 mode 分开——和 strm_generate 一样。
        preview = str(job.get("mode") or "") == "preview"
        root = str(getattr(config, "tempDir", "") or "").strip().rstrip("/")
        if not root:
            raise RuntimeError("请先在配置中心填写 115 临时目录")
        target_dir = str(getattr(config, "targetDir", "") or "").strip()
        if not target_dir:
            raise RuntimeError("请先在配置中心填写云端媒体目录")
        local_root = Path(str(getattr(config, "localMediaRoot", "") or ""))
        drive, client = self.dependencies.temp_drive()
        inventory_context = freeze_inventory_context(config, local_writes.root, drive_id=drive["id"])
        self.dependencies.jobs.bind_inventory_drive(job["id"], drive["id"])
        root_id = await client.get_dir_id(root)

        # ---- 盘点 ----
        async def on_directory(visited: int, path: str) -> None:
            self.dependencies.checkpoint(job["id"])
            if visited % 5 == 0:
                self.dependencies.jobs.progress(
                    job["id"], "scan", f"已读取 {visited} 个临时目录",
                    visited, None, indeterminate=True,
                )
            await asyncio.sleep(0)

        self.dependencies.jobs.progress(
            job["id"], "scan", f"正在盘点 {root}", 0, None, indeterminate=True,
        )
        entries = await walk_cloud_entries(
            client, root, on_directory=on_directory,
            max_directories=self.dependencies.temp_cleanup_max_directories,
            excluded_roots={root + "/人工入库"},
        )

        reserved_dirs, reserved_ids = self.temp_reserved(drive["id"])
        subscriptions = [
            dict(item) for item in self.dependencies.subscriptions.fetch_all(True)
        ]
        seasons_by_tmdb, max_episode_by_tmdb = self.temp_episode_space(subscriptions, config=config)

        tally = {
            "organized": 0, "deduped": 0, "dropped": 0,
            "reserved": 0, "repointed": 0,
        }
        unknown: List[str] = []
        sidecars: List[str] = []
        touched: Dict[str, Dict[str, Any]] = {}
        errors = 0
        writes = 0
        budget_reached = False

        self.dependencies.jobs.progress(
            job["id"], "organize", f"临时目录里有 {len(entries)} 个文件待处理",
            0, len(entries) or 1, indeterminate=False,
        )
        for index, entry in enumerate(entries, 1):
            self.dependencies.checkpoint(job["id"])
            if writes >= self.dependencies.temp_organize_max_writes:
                budget_reached = True
                break
            path = str(entry.path)
            if str(entry.id) in reserved_ids or self._reserved_path(path, reserved_dirs):
                tally["reserved"] += 1
                continue
            suffix = Path(entry.name).suffix.lower()
            if suffix not in VIDEO_EXTENSIONS:
                if suffix in self.dependencies.temp_sidecar_extensions:
                    sidecars.append(path)
                    continue
                if not preview:
                    try:
                        await client.delete_file_id(entry.id, entry.parent_id)
                    except (Pan115CircuitOpenError, Pan115CredentialError,
                            _CancelledAtCheckpoint):
                        raise
                    except Exception:
                        logger.exception("Dropping temp file %s failed", path)
                        errors += 1
                        continue
                    writes += 1
                tally["dropped"] += 1
                continue

            subscription = self.temp_claim(entry.name, subscriptions)
            if not subscription:
                unknown.append(path)
                continue
            tmdb_id = int(subscription["tmdb_id"])
            movie = subscription.get("kind") == "movie"
            season: Optional[int] = None
            episode: Optional[int] = None
            if movie:
                if is_movie_extra(entry.name):
                    # 预告和样片不是这部电影，既不该顶替库里的正片，也不该在库里
                    # 空着的时候被当成正片搬进去。
                    unknown.append(path)
                    continue
            else:
                found = EpisodeFileMatcher.identify(
                    "/".join(path.split("/")[-2:]),
                    sorted(seasons_by_tmdb.get(tmdb_id, {1})),
                    max_episode_by_tmdb.get(tmdb_id, 200),
                )
                if not found:
                    unknown.append(path)
                    continue
                season, episode = found

            task = {
                "title": subscription.get("title"),
                "tmdb_id": tmdb_id,
                "media_kind": "movie" if movie else "tv",
                "season": season,
                "episode": episode,
            }
            metadata = {
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": tmdb_id,
            }
            category = self.dependencies.category(subscription)
            try:
                identity = identity_title(task, metadata)
            except ValueError:
                unknown.append(path)
                continue
            try:
                result = await self.dependencies.organizer.organize_task_file(
                    client, entry, task, category, target_dir,
                    metadata=metadata, rule=config.organizeDedupeRule,
                    dry_run=preview,
                )
            except (Pan115CircuitOpenError, Pan115CredentialError, _CancelledAtCheckpoint):
                raise
            except Exception:
                logger.exception("Organizing leftover %s failed", path)
                errors += 1
                continue

            removed = [str(item) for item in (result.get("removed") or [])]
            if not preview:
                # 删掉的可能不止本次这一份：库里同集的其他副本也在里面，它们的
                # STRM 和 NFO 一起失效。
                if str(config.localMediaRoot or "").strip() and removed:
                    def remove_local(conn, stop, removed=tuple(removed)):
                        if stop.is_set():
                            raise RuntimeError("local_mutation_cancelled")
                        owner = LocalMediaWrites(conn, config, root=local_writes.root, owner_id=job["id"])
                        owner.remove_replaced(config.localMediaRoot, target_dir, removed)

                    await filesystem_work(self.dependencies.conn,
                                          lambda: self.dependencies.checkpoint(job["id"]), remove_local)
            kept_existing = bool(result.get("keptExisting"))
            if not preview:
                writes += len(removed) + (0 if kept_existing else 2)
            if kept_existing:
                tally["deduped"] += 1
            else:
                tally["organized"] += 1
                touched.setdefault(f"{category}/{identity}", {
                    "tmdbId": tmdb_id,
                    "kind": "movie" if movie else "tv",
                    "dir": str(local_root / category / identity),
                })
            basis = "画质" if config.organizeDedupeRule == "quality" else "体积"
            lines = decision_lines(result.get("decision"))
            tally["repointed"] += self.temp_repoint_tasks(
                tmdb_id, removed, str(result["cloudPath"]),
                result.get("cloudFileId") or entry.id,
                result.get("pickcode") or entry.pickcode,
                "\n".join([
                    f"整理临时目录：同集只留{basis}更优的一份，任务已改指该文件",
                    *lines,
                ]),
                dry_run=preview, config=config,
            )
            if lines:
                # 每一次去重都单独记一条，不只是累加计数：这一步删了文件，而删
                # 完之后能查的只有事件——两边分别是什么、谁赢了、凭哪一条赢的，
                # 不写在这里就再也拼不回来。
                self.dependencies.jobs.progress(
                    job["id"], "organize",
                    "\n".join([
                        f"{'预演 · ' if preview else ''}同集去重 {identity}", *lines,
                    ]),
                    index, len(entries),
                )
            elif index % 5 == 0 or not kept_existing:
                self.dependencies.jobs.progress(
                    job["id"], "organize",
                    f"已处理 {index}/{len(entries)} 个文件",
                    index, len(entries),
                )

        # ---- 空目录清扫 ----
        # 预演不扫：目录是在文件搬走之后才变空的，这会儿去数只会数出 0，
        # 报一个「将删除 0 个空文件夹」比不报更容易让人误会。
        swept = 0
        if not preview:
            swept, sweep_errors = await self.temp_sweep(job, client, root, root_id, drive["id"])
            errors += sweep_errors

        # ---- 报告 ----
        if unknown:
            self.dependencies.jobs.progress(
                job["id"], "organize",
                "认不出归属、已原样保留的视频："
                + "、".join(
                    Path(name).name
                    for name in unknown[: self.dependencies.temp_organize_report_limit]
                )
                + ("…" if len(unknown) > self.dependencies.temp_organize_report_limit else ""),
            )
        if sidecars:
            self.dependencies.jobs.progress(
                job["id"], "organize",
                "整理不搬字幕，以下字幕已原样保留："
                + "、".join(
                    Path(name).name
                    for name in sidecars[: self.dependencies.temp_organize_report_limit]
                )
                + ("…" if len(sidecars) > self.dependencies.temp_organize_report_limit else ""),
            )
        self.dependencies.jobs.update_metadata(job["id"], {
            **_json(self.dependencies.jobs.get(job["id"])["metadata_json"]),
            "unknownFiles": unknown[:200],
            "keptSidecars": sidecars[:200],
            "tally": tally,
        })

        # ---- 后续作业 ----
        # 预演不排：补 STRM、刮削、扫描本地资产 都是真写盘，而预演里那些文件
        # 一个也没搬进去。
        follow_ups = [] if preview else sorted(touched.items())
        for subpath, info in follow_ups:
            follow = self.dependencies.enqueue_strm_generate(
                source="temp_organize", mode="apply", subpath=subpath,
                inventory_context=inventory_context,
            )
            self.dependencies.jobs.relate(
                job["id"], "job_run", follow["jobId"], "related", f"补建 {subpath} 的 STRM",
            )
            try:
                scrape = self.dependencies.enqueue_metadata_scrape(
                    tmdb_id=info["tmdbId"], kind=info["kind"],
                    media_dir=info["dir"], source="temp_organize",
                    inventory_context=inventory_context,
                )
            except ValueError as exc:
                if str(exc) != "followup_inventory_context_conflict":
                    raise
                errors += 1
                self.dependencies.jobs.progress(job["id"], "organize", f"{subpath} 有其他目录上下文的刮削作业，请稍后补扫")
                continue
            self.dependencies.jobs.relate(
                job["id"], "job_run", scrape["jobId"], "related", f"刮削 {subpath}",
            )
        if local_writes.root_id and not preview:
            dirty = self.dependencies.conn.execute("""SELECT 1 FROM asset_root r
                LEFT JOIN asset_scan s ON s.id=r.published_scan_id
                WHERE r.id=? AND r.change_seq>COALESCE(s.base_change_seq,0)""", (local_writes.root_id,)).fetchone()
            if dirty:
                sync = self.dependencies.enqueue_scan(local_writes.root_id, "temp_organize")
                self.dependencies.jobs.relate(
                    job["id"], "job_run", sync["jobId"], "related", "扫描本地库存",
                )

        if preview:
            summary = (
                f"预演：将入库 {tally['organized']} 个，"
                f"库里已有同集将删除 {tally['deduped']} 个，"
                f"杂项将删除 {tally['dropped']} 个，"
                f"保留 {len(unknown)} 个认不出的视频、{len(sidecars)} 个字幕"
            )
            if tally["reserved"]:
                summary += f"；{tally['reserved']} 个文件仍有任务在用，会跳过"
            if tally["repointed"]:
                summary += f"；{tally['repointed']} 个任务的指向会跟着改"
            summary += "。本次没有动过任何文件，空文件夹要等文件真的搬走之后才数得出来"
        else:
            summary = (
                f"入库 {tally['organized']} 个，"
                f"库里已有同集删除 {tally['deduped']} 个，"
                f"杂项删除 {tally['dropped']} 个，"
                f"保留 {len(unknown)} 个认不出的视频、{len(sidecars)} 个字幕，"
                f"删除 {swept} 个空文件夹"
            )
            if tally["reserved"]:
                summary += f"；{tally['reserved']} 个文件仍有任务在用，已跳过"
            if tally["repointed"]:
                summary += f"；{tally['repointed']} 个任务已改指新文件"
            if budget_reached:
                summary += f"（写操作达到 {self.dependencies.temp_organize_max_writes} 次上限，本次未走完）"
        self.dependencies.jobs.progress(
            job["id"], "organize", summary, len(entries), len(entries) or 1,
        )
        if errors:
            raise RuntimeError(f"{errors} 个文件或目录处理失败")

    def temp_episode_space(
        self, subscriptions: Sequence[Dict[str, Any]], *, config: AppConfig | None = None
    ) -> Tuple[Dict[int, Set[int]], Dict[int, int]]:
        """每部作品的候选季号与集号上限，全部从本地已有的东西读出来。

        订阅自己的季、任务表里出现过的季、媒体库本地目录下的 ``Season N``——三处
        合起来就是这部剧可能的季。集号上限只是给 ``identify`` 划一个候选范围，
        用已知最大集数加 50 兜一层余量；下限 200 是为了让一部还没建过任务的长番
        也认得出集号，同时正好落在 ``240/360/480`` 这些假集号之下。
        """

        seasons: Dict[int, Set[int]] = {}
        max_episode: Dict[int, int] = {}
        for row in self.dependencies.conn.execute(
            """SELECT tmdb_id, season, MAX(episode) AS max_episode
                 FROM pipeline_task WHERE tmdb_id IS NOT NULL
                GROUP BY tmdb_id, season"""
        ).fetchall():
            key = int(row["tmdb_id"])
            seasons.setdefault(key, set()).add(int(row["season"] or 1))
            max_episode[key] = max(
                max_episode.get(key, 0), int(row["max_episode"] or 0)
            )
        selected_config = config if config is not None else self.dependencies.config
        local_root = Path(str(getattr(selected_config, "localMediaRoot", "") or ""))
        for subscription in subscriptions:
            raw = subscription.get("tmdb_id")
            if raw is None:
                continue
            key = int(raw)
            seasons.setdefault(key, set()).add(int(subscription.get("season") or 1))
            try:
                identity = identity_title(
                    {"title": subscription.get("title"), "tmdb_id": key},
                    {
                        "title": subscription.get("title"),
                        "release_date": subscription.get("release_date"),
                        "first_air_date": subscription.get("first_air_date"),
                        "tmdb_id": key,
                    },
                )
            except ValueError:
                continue
            folder = local_root / self.dependencies.category(subscription) / identity
            if not folder.is_dir():
                continue
            for child in folder.iterdir():
                match = self.dependencies.season_dir_re.match(child.name)
                if child.is_dir() and match:
                    seasons[key].add(int(match.group(1)))
        return seasons, {
            key: min(2000, max(value + 50, 200)) for key, value in max_episode.items()
        }

    async def temp_sweep(
        self, job: Dict[str, Any], client: Any, root: str, root_id: str, drive_id: str
    ) -> Tuple[int, int]:
        """Drop the 115 temp directories that 整理 emptied out.

        Every receive lands in its own folder -- 115 makes one for an offline
        download, and we make one per series for a share (see
        ``PipelineEngine._transfer_target_dir``).  整理 moves the file into the
        library and the folder stays behind forever; nothing ever removed them.
        They are not merely untidy: ``_snapshot_temp`` walks at most 20
        directories, so a temp root that keeps growing eventually stops finding
        the files a transfer just received.

        A directory goes only when its own listing is empty and every child was
        emptied first, and only when 115 really answered -- ``strict`` makes a
        failed listing raise instead of reading as "nothing in here".  Deletion
        is 115's own 回收站, so a wrong call stays reversible.
        """

        removed: List[str] = []
        state = {"kept": 0, "errors": 0, "visited": 0}
        reserved_dirs, _ = self.temp_reserved(drive_id)

        async def sweep(path: str, dir_id: str, depth: int) -> bool:
            """Whether ``path`` holds nothing once its children are handled."""

            self.dependencies.checkpoint(job["id"])
            if self._reserved_path(path, reserved_dirs):
                return False
            state["visited"] += 1
            if state["visited"] > self.dependencies.temp_cleanup_max_directories:
                return False
            if depth > self.dependencies.temp_cleanup_max_depth:
                return False
            empty = True
            for item in await client.list(path, strict=True):
                if not item.is_directory:
                    empty = False
                    continue
                if item.path.rstrip("/") == root.rstrip("/") + "/人工入库":
                    empty = False
                    continue
                try:
                    if not await sweep(item.path, item.id, depth + 1):
                        empty = False
                        state["kept"] += 1
                        continue
                    await client.delete_file_id(item.id, dir_id)
                    removed.append(item.path)
                    self.dependencies.jobs.progress(
                        job["id"], "system", f"已删除 {len(removed)} 个空文件夹",
                        len(removed), len(removed) + state["kept"],
                    )
                except (Pan115CircuitOpenError, Pan115CredentialError, _CancelledAtCheckpoint):
                    raise
                except Exception:
                    logger.exception("Cleaning 115 temp directory %s failed", item.path)
                    state["errors"] += 1
                    empty = False
            return empty and not any(directory.startswith(path + "/") for directory in reserved_dirs)

        # The root itself is configuration, not leftovers -- it stays whatever
        # it holds.  A listing failure here fails the job: a sweep that cannot
        # read the directory it sweeps has nothing to report.
        await sweep(root, root_id, 0)
        return len(removed), state["errors"]

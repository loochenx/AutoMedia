"""TempImportJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from datetime import timedelta
from typing import Callable, Awaitable, TYPE_CHECKING
from app.application.organize_operation_ledger import OrganizeOperationLedger
from app.config import AppConfig
from app.db import SubscriptionRepo
from app.services.pan115 import Pan115Client
from app.services.temp_import import TempPan115Client
from app.services.season_alias import SeasonAliasStore
from app.services.organizer import AutoOrganizer
from app.services.tmdb import TMDBClient
from app.job_center.store import JobStore
if TYPE_CHECKING:
    from app.services.temp_import_run import TempImportRun


from dataclasses import dataclass
from copy import deepcopy
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from app.domain import (
    normalize_title,
)
from app.pipeline_store import iso, utcnow
from app.services.local_media import LocalMediaWrites
from app.services.pan115_guard import (
    safe_error_text,
)
from app.services.organizer import (
    VIDEO_EXTENSIONS,
    identity_title,
    is_movie_extra,
)
from app.services.season_alias import (
    translate,
)
from app.services.scraper import (
    tmdb_id_from_folder,
)
from app.services.strm_plan import (
    APPLY_SAFE,
    build_plan,
    walk_cloud_entries,
)
from app.services.temp_import import (
    MAX_FILES as TEMP_IMPORT_MAX_FILES,
    cloud_from_snapshot,
    cloud_snapshot,
    confident_movie_match,
    episode_hint,
    fingerprint,
    group_key,
    group_title,
    manual_root,
)

from app.file_work import filesystem_work

from .constants import (
    _JobDeferred,
    _json,
)


@dataclass(frozen=True)
class TempImportJobsDependencies:
    aliases: SeasonAliasStore
    category: Callable[[dict], str]
    local_writes: LocalMediaWrites
    checkpoint: Callable[[str], None]
    config: AppConfig
    conn: sqlite3.Connection
    default_drive: Callable[[], tuple[dict, Pan115Client]]
    enqueue_inventory_scan: Callable[..., dict]
    enqueue_scan: Callable[..., dict]
    jobs: JobStore
    organizer: AutoOrganizer
    scrape_metadata: Callable[..., Awaitable[None]]
    subscriptions: SubscriptionRepo
    temp_claim: Callable[..., dict | None]
    temp_import_batch_folders: int
    temp_import_batch_max_directories: int
    temp_import_run: TempImportRun
    temp_repoint_tasks: Callable[..., int]
    tmdb: TMDBClient | None


class TempImportJobs:
    def __init__(self, dependencies: TempImportJobsDependencies):
        self.dependencies = dependencies

    def temp_drive(self) -> Tuple[Dict[str, Any], TempPan115Client]:
        drive, existing = self.dependencies.default_drive()
        if not isinstance(existing, Pan115Client):
            # In-memory drive implementations used by local tests already
            # provide their own transport and have no proxy setting.
            return drive, existing
        return drive, TempPan115Client(
            drive["id"], drive.get("name") or "115", drive.get("configs", {}),
            None, self.dependencies.conn, direct=True,
        )

    async def temp_import_sources(self) -> Dict[str, Any]:
        root = manual_root(str(self.dependencies.config.tempDir or ""))
        if not str(self.dependencies.config.tempDir or "").strip():
            raise RuntimeError("请先配置 115 临时目录")
        _, client = self.temp_drive()
        try:
            entries = await client.list(root, strict=True, fresh=True)
        except FileNotFoundError:
            return {"root": root, "folders": [], "rootFiles": 0}
        return {"root": root,
                "folders": sorted(item.name for item in entries if item.is_directory),
                "rootFiles": sum(not item.is_directory for item in entries)}

    def temp_import_view(self, preview_id: str, offset: int = 0, limit: int = 50) -> Dict[str, Any]:
        job = self.dependencies.jobs.get(preview_id)
        if job["kind"] != "temp_import_preview":
            raise KeyError(preview_id)
        data = _json(job["metadata_json"])
        files = data.get("files") or []
        files_by_group: Dict[str, List[Dict[str, Any]]] = {}
        for item in files:
            files_by_group.setdefault(item["groupId"], []).append(item)
        public_groups = []
        for group in data.get("groups") or []:
            members = files_by_group.get(group["groupId"], [])
            recycle_count = sum(len(item.get("recycle") or []) for item in members)
            needs_review = (not group.get("selected") or len(members) > 1 or
                            recycle_count > 0 or
                            any(item.get("status") not in {"ready", "skipped"} for item in members))
            public_groups.append({**group, "needsReview": needs_review,
                                  "recycleCount": recycle_count})
        public_files = []
        for item in files[offset:offset + limit]:
            clean = {key: value for key, value in item.items() if key != "source"}
            clean["source"] = {key: value for key, value in item.get("source", {}).items()
                               if key not in {"pickcode", "parentId"}}
            public_files.append(clean)
        apply_id = data.get("applyJobId")
        apply_job = self.dependencies.jobs.get(apply_id) if apply_id else None
        apply_data = _json(apply_job["metadata_json"]) if apply_job else {}
        results = apply_data.get("files", [])
        result_by_id = {item["fileId"]: item for item in results}
        for item in public_files:
            if item["fileId"] in result_by_id:
                done = result_by_id[item["fileId"]]
                item["result"] = {key: done.get(key) for key in ("status", "error", "actualPath")}
        return {
            "jobId": preview_id, "state": job["state"],
            "error": job.get("failure_detail") or job.get("failure_code"),
            "revision": data.get("revision", 0), "groups": public_groups,
            "choices": data.get("choices") or {"groups": [], "overrides": []},
            "total": len(files), "offset": offset, "limit": limit,
            "readyCount": sum(item.get("status") == "ready" for item in files),
            "recycleCount": sum(len(item.get("recycle") or []) for item in files if item.get("status") == "ready"),
            "items": public_files, "sidecars": data.get("sidecars", 0),
            "note": data.get("note"), "sourceFolder": data.get("sourceFolder", ""),
            "after": data.get("after", ""), "hasMore": bool(data.get("hasMore")),
            "nextCursor": data.get("nextCursor"),
            "scannedFolders": data.get("scannedFolders", 0),
            "assetScan": ({"jobId": apply_data.get("assetScanJobId"),
                           "state": self.dependencies.jobs.get(apply_data["assetScanJobId"])["state"]}
                          if apply_data.get("assetScanJobId") else None),
            "apply": ({"jobId": apply_id, "state": apply_job["state"],
                       "error": apply_job.get("failure_detail") or apply_job.get("failure_code")}
                      if apply_job else None),
        }

    async def temp_import_preview(self, job: Dict[str, Any]) -> None:
        root = manual_root(str(self.dependencies.config.tempDir or ""))
        if not str(self.dependencies.config.tempDir or "").strip():
            raise RuntimeError("请先配置 115 临时目录")
        _, client = self.temp_drive()
        options = _json(job.get("metadata_json"))
        source_folder = str(options.get("sourceFolder") or "")
        after = str(options.get("after") or "")
        try:
            root_entries = await client.list(root, strict=True, fresh=True)
        except FileNotFoundError:
            self.dependencies.jobs.update_metadata(job["id"], {
                "revision": 1, "groups": [], "files": [], "sidecars": 0,
                "choices": {"groups": [], "overrides": []},
                "sourceFolder": source_folder, "after": after,
                "note": f"{root} 尚未建立，请先在 115 中建立并放入视频",
            })
            return
        if source_folder:
            selected = next((item for item in root_entries
                             if item.is_directory and item.name == source_folder), None)
            if selected is None:
                raise RuntimeError("所选人工入库子目录已不存在，请重新选择")
            scope_root = selected.path
            direct = await client.list(scope_root, strict=True, fresh=True)
        else:
            scope_root = root
            direct = root_entries
        folders = sorted((item for item in direct if item.is_directory and item.name > after),
                         key=lambda item: item.name)
        batch = folders[:self.dependencies.temp_import_batch_folders]
        has_more = len(folders) > len(batch)
        entries = [item for item in direct if not item.is_directory] if not after else []
        visited = 1

        async def count_directory(_count: int, _path: str) -> None:
            nonlocal visited
            visited += 1
            if visited > self.dependencies.temp_import_batch_max_directories:
                raise RuntimeError("本批目录过多，请缩小人工入库子目录后重试")

        for folder in batch:
            self.dependencies.checkpoint(job["id"])
            entries.extend(await walk_cloud_entries(
                client, folder.path,
                max_directories=self.dependencies.temp_import_batch_max_directories,
                on_directory=count_directory,
            ))
        videos = [row for row in entries if Path(row.name).suffix.lower() in VIDEO_EXTENSIONS]
        if len(videos) > TEMP_IMPORT_MAX_FILES:
            raise RuntimeError(f"人工入库目录超过 {TEMP_IMPORT_MAX_FILES} 个视频，请分批处理")
        grouped: Dict[str, List[Any]] = {}
        for entry in videos:
            key = group_key(entry.path, scope_root)
            grouped.setdefault(key, []).append(entry)
        subscriptions = [dict(row) for row in self.dependencies.subscriptions.fetch_all(True)]
        groups: List[Dict[str, Any]] = []
        files: List[Dict[str, Any]] = []
        selections = []
        for index, (key, members) in enumerate(sorted(grouped.items()), 1):
            self.dependencies.checkpoint(job["id"])
            group_id = hashlib.sha256(key.encode()).hexdigest()[:16]
            title = group_title(members[0].path, scope_root)
            declared = tmdb_id_from_folder(key)
            claimed = [self.dependencies.temp_claim(item.name, subscriptions) for item in members]
            known = {int(row["tmdb_id"]): row for row in claimed if row}
            subscription = next(iter(known.values())) if len(known) == 1 else next(
                (row for row in subscriptions if declared and int(row["tmdb_id"]) == declared), None,
            )
            kind_hint = "movie" if ("电影" in (source_folder + key) or
                                    (subscription and subscription.get("kind") == "movie")) else "tv"
            candidates: List[Dict[str, Any]] = []
            if self.dependencies.tmdb and title:
                searches = [kind_hint] if "电影" in (source_folder + key) or "剧集" in (source_folder + key) else ["tv", "movie"]
                for kind in searches:
                    found = (await self.dependencies.tmdb.search_movie(title) if kind == "movie"
                             else await self.dependencies.tmdb.search_tv(title))
                    for candidate in found[:5]:
                        item = candidate.to_dict()
                        item["kind"] = kind
                        item["exact"] = normalize_title(item["title"]) == normalize_title(title)
                        candidates.append(item)
            candidates.sort(key=lambda item: (not item["exact"], item["kind"] != kind_hint))
            group = {"groupId": group_id, "folder": key, "query": title,
                     "candidates": candidates[:8], "subscriptionId": subscription.get("id") if subscription else None,
                     "selected": bool(subscription),
                     "tmdbId": int(subscription["tmdb_id"]) if subscription else None,
                     "kind": subscription.get("kind") if subscription else kind_hint,
                     "category": self.dependencies.category(subscription) if subscription else
                     ("电影" if kind_hint == "movie" else "动漫" if "动漫" in key or "国漫" in key else "剧集"),
                     "title": subscription.get("title") if subscription else None,
                     "releaseDate": (subscription.get("release_date") or subscription.get("first_air_date")) if subscription else None,
                     "matchSource": "subscription" if subscription else None,
                     "fileCount": len(members)}
            if not subscription:
                exact_movie = confident_movie_match(group)
                if exact_movie:
                    group.update({"selected": True, "tmdbId": int(exact_movie["id"]),
                                  "kind": "movie", "category": "电影",
                                  "title": exact_movie["title"],
                                  "releaseDate": exact_movie["releaseDate"],
                                  "matchSource": "exact_year"})
            groups.append(group)
            if group["selected"]:
                selections.append({"groupId": group_id, "tmdbId": group["tmdbId"],
                                   "kind": group["kind"], "category": group["category"]})
            for entry in members:
                files.append({"fileId": entry.id, "groupId": group_id,
                              "source": cloud_snapshot(entry), "status": "unresolved"})
            self.dependencies.jobs.progress(job["id"], "scan", f"已检查 {index}/{len(grouped)} 组",
                                index, len(grouped))
        carried_overrides: List[Dict[str, Any]] = []
        if options.get("carryFrom"):
            try:
                previous = self.dependencies.jobs.get(str(options["carryFrom"]))
            except KeyError:
                previous = None
            if previous and previous["kind"] == "temp_import_preview" and previous["state"] == "succeeded":
                old = _json(previous["metadata_json"])
                if (old.get("sourceFolder", "") == source_folder and
                        old.get("after", "") == after and not old.get("applyJobId")):
                    old_groups = {row["groupId"]: row for row in old.get("groups") or []}
                    old_files: Dict[str, Set[str]] = {}
                    new_files: Dict[str, Set[str]] = {}
                    for row in old.get("files") or []:
                        old_files.setdefault(row["groupId"], set()).add(row["fileId"])
                    for row in files:
                        new_files.setdefault(row["groupId"], set()).add(row["fileId"])
                    group_by_id = {row["groupId"]: row for row in groups}
                    for choice in old.get("choices", {}).get("groups") or []:
                        group_id = choice.get("groupId")
                        if group_id not in group_by_id or old_files.get(group_id) != new_files.get(group_id):
                            continue
                        group = group_by_id[group_id]
                        prior = old_groups.get(group_id) or {}
                        if (prior.get("matchSource") != "manual" and
                                any(row["groupId"] == group_id and row == choice for row in selections)):
                            continue
                        selections = [row for row in selections if row["groupId"] != group_id]
                        selections.append(choice)
                        same_work = int(prior.get("tmdbId") or 0) == int(choice.get("tmdbId") or 0)
                        group.update({"selected": True, "tmdbId": choice["tmdbId"],
                                      "kind": choice["kind"], "category": choice["category"],
                                      "title": prior.get("title") if same_work else None,
                                      "releaseDate": prior.get("releaseDate") if same_work else None,
                                      "matchSource": "manual"})
                    allowed_ids = {row["fileId"] for row in files}
                    carried_overrides = [row for row in old.get("choices", {}).get("overrides") or []
                                         if row.get("fileId") in allowed_ids]
        data: Dict[str, Any] = {"revision": 0, "groups": groups, "files": files,
                "sidecars": len(entries) - len(videos),
                "choices": {"groups": selections, "overrides": carried_overrides},
                "sourceFolder": source_folder, "after": after,
                "hasMore": has_more,
                "nextCursor": batch[-1].name if has_more and batch else None,
                "scannedFolders": len(batch),
                "note": ("本批没有视频，可继续下一批" if not videos and has_more else
                         "本批没有视频" if not videos else None)}
        self.dependencies.jobs.update_metadata(job["id"], data)
        await self.prepare_temp_import(preview_id=job["id"], revision=0,
                                       choices=data["choices"], initial=True)

    async def prepare_temp_import(
        self, *, preview_id: str, revision: int, choices: Dict[str, Any],
        initial: bool = False,
    ) -> Dict[str, Any]:
        job = self.dependencies.jobs.get(preview_id)
        if job["kind"] != "temp_import_preview" or (not initial and job["state"] != "succeeded"):
            raise ValueError("预演尚未完成")
        data = _json(job["metadata_json"])
        if int(data.get("revision") or 0) != int(revision):
            raise ValueError("预演版本已变化，请刷新后重试")
        if data.get("applyJobId"):
            raise ValueError("本次预演已经提交入库，请重新扫描")
        group_rows = {row["groupId"]: row for row in data.get("groups") or []}
        selections = {row["groupId"]: row for row in choices.get("groups") or []}
        overrides = {row["fileId"]: row for row in choices.get("overrides") or []}
        if len(selections) != len(choices.get("groups") or []):
            raise ValueError("有重复的作品选择")
        if any(key not in group_rows for key in selections):
            raise ValueError("作品分组已变化，请重新扫描")
        file_ids = {row["fileId"] for row in data.get("files") or []}
        if any(key not in file_ids for key in overrides):
            raise ValueError("视频文件已变化，请重新扫描")
        _, client = self.temp_drive()
        details: Dict[str, Dict[str, Any]] = {}
        for group_id, selection in selections.items():
            tmdb_id = int(selection.get("tmdbId") or 0)
            kind = str(selection.get("kind") or "")
            category = str(selection.get("category") or "")
            if tmdb_id <= 0 or kind not in {"tv", "movie"}:
                raise ValueError("请选择有效的 TMDB 作品和类型")
            if category not in {"电影", "剧集", "动漫", "综艺"}:
                raise ValueError("请选择入库分类")
            if (kind == "movie") != (category == "电影"):
                raise ValueError("电影必须放入电影分类，剧集不能放入电影分类")
            existing = group_rows[group_id]
            if existing.get("tmdbId") == tmdb_id and existing.get("kind") == kind and existing.get("title"):
                title = existing["title"]
                release_date = existing.get("releaseDate")
            else:
                if not self.dependencies.tmdb:
                    raise ValueError("TMDB 未配置，无法核对所选作品")
                detail = await self.dependencies.tmdb.media_details(kind, tmdb_id)
                if int(detail.get("id") or 0) != tmdb_id or not detail.get("title"):
                    raise ValueError("TMDB 条目无效")
                title = detail["title"]
                release_date = detail.get("releaseDate")
            details[group_id] = {"tmdbId": tmdb_id, "kind": kind,
                                 "category": category, "title": title,
                                 "releaseDate": release_date,
                                 "targetSeason": selection.get("targetSeason"),
                                 "episodeOffset": selection.get("episodeOffset")}
            same_work = (int(existing.get("tmdbId") or 0) == tmdb_id and
                         existing.get("kind") == kind and existing.get("category") == category)
            group_rows[group_id] = {**existing, **details[group_id], "selected": True,
                                    "matchSource": existing.get("matchSource") if same_work else "manual"}

        files = []
        source_files = data.get("files") or []
        for index, item in enumerate(source_files, 1):
            if initial and (index == 1 or index % 10 == 0 or index == len(source_files)):
                self.dependencies.jobs.progress(preview_id, "plan", f"正在核对 {index}/{len(source_files)} 个视频",
                                    index, len(source_files))
            row = {**item, "plan": None, "sameEpisode": [], "recycle": [],
                   "error": None, "season": None, "episode": None,
                   "sourceFingerprint": None, "rivalsFingerprint": None}
            override = overrides.get(row["fileId"] or "", {})
            if override.get("skip"):
                row["status"] = "skipped"
                files.append(row)
                continue
            group = group_rows[row["groupId"]]
            selected = details.get(row["groupId"])
            if not selected:
                row["status"] = "choose_work"
                files.append(row)
                continue
            source = cloud_from_snapshot(row["source"])
            if not source.pickcode:
                row["status"], row["error"] = "unresolved", "115 未提供播放凭证"
                files.append(row)
                continue
            try:
                parent = str(Path(source.path).parent)
                current = next((entry for entry in await client.list(parent, strict=True, fresh=True)
                                if entry.id == source.id), None)
                if not current or fingerprint([cloud_snapshot(current)]) != fingerprint([row["source"]]):
                    row["status"], row["error"] = "stale", "源文件已变化，请重新扫描"
                    files.append(row)
                    continue
                season = episode = None
                if selected["kind"] == "movie":
                    if is_movie_extra(source.name):
                        row["status"], row["error"] = "unresolved", "预告或样片不能作为电影正片入库"
                        files.append(row)
                        continue
                else:
                    hint = episode_hint(source.name, group["folder"], selected.get("targetSeason"))
                    if hint:
                        season, episode = hint
                        if selected.get("targetSeason") is not None or selected.get("episodeOffset") is not None:
                            season = int(selected["targetSeason"] if selected.get("targetSeason") is not None else hint[0])
                            episode = hint[1] + int(selected.get("episodeOffset") or 0)
                        else:
                            mapped = translate(
                                self.dependencies.aliases.applied_map(selected["tmdbId"]),
                                season, episode,
                            )
                            if mapped:
                                season, episode = mapped
                    if override.get("season") is not None:
                        season = int(override["season"])
                    if override.get("episode") is not None:
                        episode = int(override["episode"])
                    if season is None or episode is None or not 0 <= season <= 99 or not 1 <= episode <= 9999:
                        row["status"], row["error"] = "unresolved", "无法确定季集，请手动填写"
                        files.append(row)
                        continue
                row["season"], row["episode"] = season, episode
                task = {"title": selected["title"], "tmdb_id": selected["tmdbId"],
                        "media_kind": selected["kind"], "season": season, "episode": episode}
                metadata = {"title": selected["title"], "tmdb_id": selected["tmdbId"],
                            "release_date": selected.get("releaseDate")}
                plan = await self.dependencies.organizer.organize_task_file(
                    client, current, task, selected["category"],
                    self.dependencies.config.targetDir, metadata=metadata,
                    rule="quality", dry_run=True,
                )
                target_items = await client.list(plan["targetFolder"], strict=True, fresh=True) if (
                    await self.temp_dir_exists(client, plan["targetFolder"])) else []
                rivals = AutoOrganizer._same_media(target_items, task, source.id)
                row.update({"status": "ready", "plan": plan,
                            "sameEpisode": [{"id": rival.id, "name": rival.name,
                                             "path": rival.path, "size": rival.size} for rival in rivals],
                            "recycle": plan.get("removed") or [],
                            "sourceFingerprint": fingerprint([cloud_snapshot(current)]),
                            "rivalsFingerprint": fingerprint([cloud_snapshot(rival) for rival in rivals])})
            except Exception as exc:
                row["status"], row["error"] = "unresolved", safe_error_text(exc)
            files.append(row)
        data.update({"revision": int(revision) + 1, "groups": list(group_rows.values()),
                     "files": files, "choices": choices})
        self.dependencies.jobs.update_metadata(preview_id, data)
        return self.temp_import_view(preview_id)

    @staticmethod
    async def temp_dir_exists(client: TempPan115Client, path: str) -> bool:
        try:
            await client.get_dir_id(path)
            return True
        except FileNotFoundError:
            return False

    async def temp_import_apply(self, job: Dict[str, Any]) -> None:
        config = deepcopy(self.dependencies.config)
        writes = LocalMediaWrites(self.dependencies.conn, config,
                                  root=self.dependencies.local_writes.root, owner_id=job["id"])
        data = _json(self.dependencies.jobs.get(job["id"])["metadata_json"])
        if data.get("runId"):
            data = self.dependencies.temp_import_run.load_apply(data)
        groups = {row["groupId"]: row for row in data["groups"]}
        files = data["files"]
        drive, client = self.temp_drive()
        self.dependencies.jobs.bind_inventory_drive(job["id"], drive["id"])
        data["executionDriveId"] = drive["id"]
        failures = 0

        def save() -> None:
            if data.get("runId"):
                self.dependencies.temp_import_run.mirror_apply(data, job["id"])
                self.dependencies.jobs.update_metadata(job["id"], {
                    key: value for key, value in data.items() if key not in {"groups", "files"}
                })
            else:
                self.dependencies.jobs.update_metadata(job["id"], data)

        move_cursor = int(data.get("moveCursor") or 0) if data.get("runId") else 0
        for index, row in enumerate(files, 1):
            self.dependencies.checkpoint(job["id"])
            if data.get("runId") and index <= move_cursor:
                continue
            if data.get("runId") and index > move_cursor + 20:
                self.dependencies.jobs.defer(job["id"], "organize", f"已核对 {index - 1}/{len(files)} 个文件",
                                 iso(utcnow() + timedelta(seconds=2)))
                raise _JobDeferred()
            if row["status"] not in {"ready", "failed", "writing", "uncertain"}:
                if data.get("runId"):
                    data["moveCursor"] = index
                    save()
                continue
            group = groups[row["groupId"]]
            source = cloud_from_snapshot(row["source"])
            planned = row["plan"]
            task = {"title": group["title"], "tmdb_id": group["tmdbId"],
                    "media_kind": group["kind"], "season": row["season"],
                    "episode": row["episode"]}
            metadata = {"title": group["title"], "tmdb_id": group["tmdbId"],
                        "release_date": group.get("releaseDate")}
            def fence() -> None:
                self.dependencies.checkpoint(job["id"])

            ledger = OrganizeOperationLedger.for_file(
                self.dependencies.conn, drive["id"], source.id, "manual_import",
                {"source": row["source"], "plan": planned, "rivals": row.get("rivalsFingerprint"),
                 "targetDir": config.targetDir, "tempDir": config.tempDir, "localRoot": str(config.localMediaRoot),
                 "binding": {key: (writes.root or {}).get(key) for key in ("id", "binding_version")},
                 "task": task, "metadata": metadata, "category": group["category"]}, fence,
            )

            try:
                prepared = ledger.prepared()
                if prepared is not None:
                    # After restart, a fresh observation is mandatory before
                    # the ledger can continue to a different write step.
                    result = await self.dependencies.organizer.organize_task_file(
                        client, source, task, group["category"], config.targetDir,
                        metadata=metadata, rule="quality", expected_plan=planned,
                        prepared_intent=prepared, side_effect_fence=fence, operation_ledger=ledger,
                    )
                else:
                    current = next((item for item in await client.list(
                        str(Path(source.path).parent), strict=True, fresh=True) if item.id == source.id), None)
                    if current is None:
                        # A restart may happen after 115 accepted a move but before
                        # the job row was updated. The ID, not the path, proves it.
                        moved = next((item for item in await client.list(
                            planned["targetFolder"], strict=True, fresh=True) if item.id == source.id), None)
                        if (moved and moved.path == planned["cloudPath"] and not moved.is_directory
                                and moved.size == source.size and moved.pickcode == source.pickcode):
                            row.update({"status": "moved", "actualPath": moved.path,
                                        "actualPickcode": moved.pickcode or source.pickcode,
                                        "removed": planned.get("removed") or []})
                            if data.get("runId"):
                                data["moveCursor"] = index
                            save()
                            continue
                        row.update({"status": "stale", "error": "源文件不在原位置，结果不明；请重新核对"})
                        failures += 1
                        if data.get("runId"):
                            data["moveCursor"] = index
                        save()
                        continue
                    if row.get("writeAttempted"):
                        row.update({"status": "stale", "error": "上次 115 写入结果不明；源文件仍在，请重新核对"})
                        failures += 1
                        if data.get("runId"):
                            data["moveCursor"] = index
                        save()
                        continue
                    if fingerprint([cloud_snapshot(current)]) != row["sourceFingerprint"]:
                        raise ValueError("源文件已变化，请重新核对")
                    if await self.temp_dir_exists(client, planned["targetFolder"]):
                        target_items = await client.list(planned["targetFolder"], strict=True, fresh=True)
                    else:
                        target_items = []
                    rivals = AutoOrganizer._same_media(target_items, task, source.id)
                    if fingerprint([cloud_snapshot(rival) for rival in rivals]) != row["rivalsFingerprint"]:
                        raise ValueError("库中同集已变化，请重新核对")
                    fresh = await self.dependencies.organizer.organize_task_file(
                        client, current, task, group["category"],
                        config.targetDir, metadata=metadata,
                        rule="quality", dry_run=True,
                    )
                    for key in ("cloudPath", "targetFolder", "removed", "decision", "keptExisting"):
                        if fresh.get(key) != planned.get(key):
                            raise ValueError("去重结果已变化，请重新核对")
                    row["status"] = "writing"
                    row["writeAttempted"] = True
                    save()
                    result = await self.dependencies.organizer.organize_task_file(
                        client, current, task, group["category"],
                        config.targetDir, metadata=metadata,
                        rule="quality", expected_plan=planned, prepare_intent=ledger.prepare_return,
                        side_effect_fence=fence, operation_ledger=ledger,
                    )
                removed = [str(path) for path in result.get("removed") or []]
                row.update({"status": "deduped" if result.get("keptExisting") else "moved",
                            "actualPath": result["cloudPath"],
                            "actualPickcode": result.get("pickcode") or source.pickcode,
                            "removed": removed, "error": None})
                save()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if row.get("writeAttempted"):
                    try:
                        moved = next((item for item in await client.list(
                            planned["targetFolder"], strict=True, fresh=True) if item.id == source.id), None)
                        if (moved and moved.path == planned["cloudPath"] and not moved.is_directory
                                and moved.size == source.size and moved.pickcode == source.pickcode
                                and ledger.prepared() is None):
                            row.update({"status": "moved", "actualPath": moved.path,
                                        "actualPickcode": moved.pickcode or source.pickcode,
                                        "removed": planned.get("removed") or [], "error": None})
                            if data.get("runId"):
                                data["moveCursor"] = index
                            save()
                            continue
                    except Exception:
                        pass  # The result stays uncertain, never replayed blindly.
                row.update({"status": "stale" if "重新核对" in str(exc) else
                            "uncertain" if row.get("writeAttempted") else "failed",
                            "error": safe_error_text(exc)})
                failures += 1
                save()
            self.dependencies.jobs.progress(job["id"], "organize", f"已核对 {index}/{len(files)} 个文件",
                                index, len(files))
            if data.get("runId"):
                data["moveCursor"] = index
                save()

        # Each successful item has a durable state. A retry skips cloud writes
        # and resumes the local delivery steps, so an uncertain 115 write is never
        # blindly submitted again.
        successful = [row for row in files if row["status"] in {"moved", "deduped"}]
        touched: Dict[str, Dict[str, Any]] = {}
        local_root = Path(str(config.localMediaRoot))
        for row in successful:
            group = groups[row["groupId"]]
            if row.get("removed"):
                raise ValueError("原入库记录涉及替换，请核对原文件")
            if row["status"] != "moved":
                continue
            identity = identity_title(
                {"title": group["title"], "tmdb_id": group["tmdbId"]},
                {"title": group["title"], "tmdb_id": group["tmdbId"],
                 "release_date": group.get("releaseDate")},
            )
            folder = local_root / group["category"] / identity
            touched[row["groupId"]] = {"tmdbId": group["tmdbId"],
                                       "kind": group["kind"], "dir": str(folder)}
            if row.get("strmDone"):
                continue
            try:
                cloud_path = row["actualPath"]
                target_root = "/" + str(config.targetDir).strip("/")
                if not cloud_path.startswith(target_root + "/"):
                    raise ValueError("目标文件超出媒体库")
                local = (local_root / cloud_path[len(target_root) + 1:]).with_suffix(".strm")
                cloud = cloud_from_snapshot({**row["source"], "path": cloud_path,
                                            "name": Path(cloud_path).name,
                                            "pickcode": row.get("actualPickcode")})
                def publish_local(conn, stop, cloud=cloud, target_root=target_root, local=local):
                    plan = build_plan(
                        [cloud], target_root=target_root, local_root=local_root,
                        base_url=config.redirectBaseURL, drive_id=drive["id"],
                        orphan_root=local.parent, cancel_check=stop.is_set,
                    )
                    if plan.skipped_episode_mismatch:
                        raise ValueError("视频与单集目录编号不符或集号不明，请核对原文件")
                    entry = next((item for item in plan.entries if item.local_path == local), None)
                    if not entry or entry.action not in APPLY_SAFE | {"identical"}:
                        raise ValueError("STRM 位置由其他程序管理，请人工核对")
                    if stop.is_set():
                        raise RuntimeError("local_mutation_cancelled")
                    if entry.action in APPLY_SAFE:
                        local_writes = LocalMediaWrites(conn, config, root=writes.root, owner_id=job["id"])
                        local_writes.write_text(local, entry.content, expected=entry.expected)
                    return entry

                entry = await filesystem_work(self.dependencies.conn,
                                              lambda: self.dependencies.checkpoint(job["id"]), publish_local)
                row["strmDone"] = True
                # Persist exact evidence, not a synthetic subscription receipt.
                row["localPath"] = local.relative_to(local_root).as_posix()
                evidence_bytes = entry.expected.data if entry.action == "identical" and entry.expected else entry.content.encode("utf-8")
                row["strmSha256"] = hashlib.sha256(evidence_bytes).hexdigest()
                row["rootId"] = writes.root_id
                row["bindingVersion"] = writes.root["binding_version"] if writes.root else None
                row.pop("postprocessError", None)
                save()
            except Exception as exc:
                row["postprocessError"] = safe_error_text(exc)
                failures += 1
                save()

        for group_id, info in touched.items():
            if data["postprocess"].get(group_id) == "scraped":
                continue
            if any(row["status"] == "moved" and not row.get("strmDone")
                   for row in files if row["groupId"] == group_id):
                continue
            try:
                scrape_job = {**job, "metadata_json": json.dumps({
                    "tmdbId": info["tmdbId"], "kind": info["kind"], "dir": info["dir"],
                })}
                await self.dependencies.scrape_metadata(scrape_job)
                data["postprocess"][group_id] = "scraped"
                save()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                data["postprocess"][group_id] = "failed"
                data.setdefault("postprocessErrors", {})[group_id] = safe_error_text(exc)
                failures += 1
                save()
        target_prefix = "/" + str(config.targetDir).strip("/") + "/"
        library_changed = bool(touched) or any(
            str(path).startswith(target_prefix)
            for row in successful for path in row.get("removed") or []
        )
        if library_changed and writes.root_id:
            if not data.get("assetScanJobId"):
                sync = self.dependencies.enqueue_scan(writes.root_id, "temp_import")
                data["assetScanJobId"] = sync["jobId"]
                save()
                self.dependencies.jobs.relate(job["id"], "job_run", sync["jobId"], "related",
                                              "扫描本地库存")
        pending = sum(row["status"] in {"failed", "stale", "uncertain", "writing"}
                      or bool(row.get("postprocessError")) for row in files)
        pending += sum(stage == "failed" for stage in data["postprocess"].values())
        if failures or pending:
            raise RuntimeError(f"{max(failures, pending)} 项未完成，已保留逐项结果；重试会按 115 文件 ID 核对")

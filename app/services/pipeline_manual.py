from __future__ import annotations
from typing import Callable
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from app.services.runtime_scheduler import next_local_cron as next_local_cron

from app.application.pipeline_delivery_context import (
    FrozenDeliveryContext,
)
from app.domain import (
    TaskState,
)
from app.pipeline_store import PipelineStore, utcnow
from app.services.notify import season_line
from app.services.library_inventory import LibraryInventory
from app.services.organizer import (
    VIDEO_EXTENSIONS,
)
from app.services.pan115 import (
    Pan115Client,
)
from app.services.pipeline_transfer import (
    TRANSFER_RECEIVE_MAX_CHECKS as TRANSFER_RECEIVE_MAX_CHECKS,
)


logger = logging.getLogger("pipeline.manual")


class ManualPacks:
    def __init__(
        self,
        store: PipelineStore,
        snapshots: LibraryInventory,
        subscription: Callable[[str], dict],
        context: Callable[[dict], FrozenDeliveryContext],
        drive: Callable[[str], tuple[dict, Pan115Client]],
        target_dir: Callable[[dict], str],
    ):
        self.store, self.snapshots = store, snapshots
        self._subscription, self._asset_delivery_context = subscription, context
        self._drive, self._transfer_target_dir = drive, target_dir

    def unmatched_transfer_files(self, task_id: str) -> List[Dict[str, Any]]:
        """这次转存回来的视频文件，给人指认用。

        自动比对已经说过「一个也对不上」了，所以这里不再筛：整包的视频文件原样
        列出来，人看得见文件名和体积才判断得了。按体积从大到小排——正片通常是
        最大的那个，花絮和预告排在后面。
        """

        task = self.store.get_task(task_id)
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            return []
        transfer = self.store.get_transfer(transfer_id)
        files: List[Dict[str, Any]] = [
            {
                "fileId": str(item.get("id") or ""),
                "name": Path(item.get("path") or item.get("name") or "").name,
                "size": int(item.get("size") or 0),
            }
            for item in (transfer.get("discovered_files") or [])
            if str(item.get("id") or "")
            and Path(item.get("name") or "").suffix.lower() in VIDEO_EXTENSIONS
        ]
        files.sort(key=lambda item: int(item["size"]), reverse=True)
        return files

    def confirm_transfer_file(self, task_id: str, file_id: str) -> Dict[str, Any]:
        """人指认包里的哪个文件就是这一集，任务从这里接着走整理。

        比对拦下来的东西只能由人放行，而放行必须落到**具体某个文件**上——
        「这个包是对的」不是一个能执行的答案，整理要的是一个 115 文件 ID。
        文件必须出现在本次转存自己记下的清单里：那份清单是 115 回给我们的，
        不是请求里带来的，所以指认改不了「转存收到了什么」，只能在其中挑一个。

        入库的名字不受这次指认影响——``organize_task_file`` 一直按**任务**的
        季集重命名，发布组把文件叫 ``S03E01`` 也照样落成 ``S01E107``。
        """

        task = self.store.get_task(task_id)
        if (
            task["state"] != TaskState.FAILED.value
            or task.get("failure_code") != "file_not_matched"
        ):
            raise ValueError("这一集现在不需要指认文件")
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            raise ValueError("这一集没有转存记录可以指认")
        transfer = self.store.get_transfer(transfer_id)
        chosen = next(
            (
                item
                for item in (transfer.get("discovered_files") or [])
                if str(item.get("id") or "") == str(file_id)
                and Path(item.get("name") or "").suffix.lower() in VIDEO_EXTENSIONS
            ),
            None,
        )
        if chosen is None:
            raise ValueError("这个文件不在本次转存回来的视频文件里")
        name = Path(chosen.get("path") or chosen["name"]).name
        target = (
            season_line(int(task["season"] or 0), [int(task["episode"] or 0)])
            if task["media_kind"] == "tv"
            else "影片"
        )
        return self.store.transition(
            task["id"],
            TaskState.PENDING_ORGANIZE,
            "transfer",
            f"人工指认「{name}」就是本集，按 {target} 入库"[:200],
            {
                "cloud_file_id": chosen["id"],
                "pickcode": chosen.get("pickcode"),
                "cloud_path": chosen["path"],
                "attempt_count": 0,
                "failure_stage": None,
                "failure_code": None,
                "failure_detail": None,
                "retryable": 0,
            },
            utcnow(),
        )

    def manual_pack_gaps(self, subscription_id: str) -> List[Dict[str, Any]]:
        """The episodes a hand-pasted pack is allowed to fill.

        Only 等待资源 counts.  An episode further down the pipeline already has
        a source and a receive of its own, and an episode the pack carries but
        no task asks for has nowhere to land -- 115 would hand us a file the
        organizer never looks at.
        """

        subscription = self._subscription(subscription_id)
        titles = (
            {
                (int(episode["season"]), int(episode["episode"])): episode.get("title")
                for episode in self.snapshots.cached_episodes(int(subscription["tmdb_id"]))
            }
            if subscription.get("kind") == "tv"
            else {}
        )
        tasks = self.store.list_tasks(subscription_id=subscription_id, limit=1000)
        gaps = [
            {
                "taskId": task["id"],
                "season": int(task.get("season") or 0),
                "episode": int(task.get("episode") or 0),
                "title": titles.get((int(task.get("season") or 0), int(task.get("episode") or 0))),
            }
            for task in tasks
            if task["state"] == TaskState.WAITING_RESOURCE.value
            and task.get("season") is not None
            and task.get("episode") is not None
        ]
        gaps.sort(key=lambda item: (item["season"], item["episode"]))
        return gaps

    def commit_manual_pack(
        self,
        subscription_id: str,
        url: str,
        selections: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Queue the receive a person confirmed on the preview table.

        Nothing here talks to 115.  The transfer is written in ``pending`` and
        the episodes walk to 待转存, which is exactly the state the engine's own
        transfer step picks up -- so the receive keeps its baseline snapshot,
        its deadline and its failure handling instead of a second, thinner copy
        of them living behind a request handler.
        """

        subscription = self._subscription(subscription_id)
        wanted = {item["taskId"]: item for item in self.manual_pack_gaps(subscription_id)}
        chosen: List[Dict[str, Any]] = []
        for item in selections:
            task_id = str(item.get("taskId") or "")
            file_id = str(item.get("fileId") or "").strip()
            if task_id not in wanted:
                raise ValueError("这一集已经不在等待资源，请重新扫描分享链接")
            if not file_id:
                raise ValueError("选中的集没有对应文件")
            chosen.append(
                {
                    "taskId": task_id,
                    "fileId": file_id,
                    "fileName": str(item.get("fileName") or "").strip() or file_id,
                }
            )
        if not chosen:
            raise ValueError("没有选择任何一集")

        first = self.store.get_task(chosen[0]["taskId"])
        context = self._asset_delivery_context(first)
        drive, _ = self._drive(context.drive_id)
        target_dir = self._transfer_target_dir(first)
        transfer = self.store.create_manual_transfer(
            url,
            drive["id"],
            target_dir,
            [item["taskId"] for item in chosen],
            [item["fileId"] for item in chosen],
        )
        for item in chosen:
            self.store.attach_manual_candidate(
                item["taskId"],
                url,
                item["fileName"],
                work_title=subscription.get("title"),
                # 人在预览表上挑中的那个文件名是外面给的，可以拿来实打实比一次。
                evidence_title=item["fileName"],
            )
        return {
            "transferId": transfer["id"],
            "targetDir": target_dir,
            "episodeCount": len(chosen),
            "fileCount": len(transfer.get("selected_file_ids") or []),
        }

    def manual_movie_gap(self, subscription_id: str) -> Optional[Dict[str, Any]]:
        """The one task a hand-pasted movie link is allowed to fill.

        ``manual_pack_gaps`` cannot answer this: it requires season and episode
        to be present, and a movie task carries neither.  That is why 手动补集
        has never worked for films -- the entry point checked a list that was
        empty by construction.  Kept as a sibling rather than folded in, so the
        per-episode checklist keeps its exact meaning.
        """

        subscription = self._subscription(subscription_id)
        if subscription.get("kind") != "movie":
            return None
        for task in self.store.list_tasks(subscription_id=subscription_id, limit=100):
            if task["state"] == TaskState.WAITING_RESOURCE.value:
                return {
                    "taskId": task["id"],
                    "season": 0,
                    "episode": 0,
                    "title": subscription.get("title"),
                }
        return None

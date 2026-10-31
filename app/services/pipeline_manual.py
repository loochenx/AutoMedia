from __future__ import annotations
from typing import Callable
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
import json
from app.transactions import repository_write
from app.services.runtime_scheduler import next_local_cron as next_local_cron

from app.application.pipeline_delivery_context import (
    FrozenDeliveryContext,
)
from app.domain import (
    TaskState,
)
from app.pipeline_store import PipelineStore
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
            and not task.get('delivery_hold_reason') and not task.get('episode_hold_reason')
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
        if len(selections)>1000:raise ValueError('一次最多选择 1000 集')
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
        if len({item['taskId'] for item in chosen})!=len(chosen):raise ValueError('同一任务只能选择一个文件')

        tasks=[self.store.get_task(item['taskId']) for item in chosen]
        if any(json.loads(task.get('delivery_context_json') or '{}').get('schema')==2 for task in tasks):
            if any(json.loads(task.get('delivery_context_json') or '{}').get('schema')!=2 for task in tasks):
                raise ValueError('历史任务与新身份任务请分开补集，以保留各自冻结范围')
            from app.services.episode_identity.manual_command import commit_prepared_pack
            contexts=[self._asset_delivery_context(task) for task in tasks]
            return commit_prepared_pack(self.store.conn,tasks,contexts,url,chosen)

        first = self.store.get_task(chosen[0]["taskId"])
        context = self._asset_delivery_context(first)
        drive, _ = self._drive(context.drive_id)
        target_dir = self._transfer_target_dir(first)
        with repository_write(self.store.conn):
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

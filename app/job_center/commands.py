"""Explicit job commands, independent of PipelineEngine and query assembly."""

from __future__ import annotations

from collections.abc import Callable
import json
import sqlite3
from typing import Any, Dict, Protocol

from app.pipeline_store import PipelineStore, iso
from .constants import PIPELINE_VISIBLE_SQL
from .store import JobStore


class MediaProjection(Protocol):
    def item(self, task: dict, include_transfer: bool = False) -> dict: ...


class JobProjections(Protocol):
    conn: sqlite3.Connection

    def detail(self, job_id: str) -> dict: ...
    @property
    def media(self) -> MediaProjection: ...
    def _job_item(self, row: dict) -> dict: ...
    def _notification_watermark(self) -> str | None: ...
    def _unread_count(self, read_before: str | None) -> int: ...


class JobCommands:
    def __init__(
        self,
        conn: sqlite3.Connection,
        tasks: PipelineStore,
        store: JobStore,
        projections: JobProjections,
        *,
        retry_media: Callable[[str], dict] | None = None,
        retry_presentation: Callable[[str], dict] | None = None,
        retry_video_size: Callable[[str], dict] | None = None,
    ):
        if tasks.conn is not conn or store.conn is not conn or projections.conn is not conn:
            raise ValueError("job_commands_connection_mismatch")
        self.conn, self.tasks, self.store, self.projections = conn, tasks, store, projections
        self.retry_media = retry_media
        self.retry_presentation = retry_presentation
        self.retry_video_size = retry_video_size

    def clear_completed(self) -> dict:
        return self.store.clear_completed()

    def clear_failed(self) -> dict:
        return self.store.clear_failed()

    def mark_notifications_read(self) -> Dict[str, Any]:
        """把水位推到当前最新的那条失败上，而不是推到 now()。

        推到 now() 会把「这次请求发出之后、下一次轮询之前」新失败的那条一起
        标掉。那条从没在任何人眼前出现过，却已经算读过了——铃铛从此对它闭嘴。
        水位也只进不退：并发的两次标已读，晚到的那次不该把水位拉回去。
        """
        newest = self.conn.execute(
            f"""SELECT MAX(updated_at) FROM (
                 SELECT updated_at FROM job_run WHERE state = 'failed' AND history_hidden_at IS NULL
                 UNION ALL
                 SELECT task.updated_at FROM pipeline_task task
                  WHERE task.state = 'failed' AND {PIPELINE_VISIBLE_SQL}
               )"""
        ).fetchone()[0]
        current = self.projections._notification_watermark()
        target = max((value for value in (newest, current) if value), default=None)
        if target and target != current:
            with self.conn:
                self.conn.execute(
                    """UPDATE notification_read_state
                       SET read_before = ?, updated_at = ? WHERE id = 1""",
                    (target, iso()),
                )
        return {"unread": self.projections._unread_count(target), "readBefore": target}

    def retry(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            if self.retry_media is None:
                raise ValueError("媒体任务重试服务不可用")
            task = self.retry_media(job_id.removeprefix("media:"))
            return self.projections.media.item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业请从对应父作业重新执行")
        stored_id = job_id.removeprefix("job:")
        job = self.store.get(stored_id)
        if job["kind"] == "emby_sync":
            raise ValueError("旧 Emby 作业已保留，请扫描本地资产")
        if job["kind"] in {"strm_video_size_maintain", "strm_video_sizes"}:
            if self.retry_video_size is None:
                raise ValueError("视频大小重试服务不可用")
            result = self.retry_video_size(stored_id)
            if not isinstance(result, dict) or not isinstance(result.get("jobId"), str):
                raise ValueError("视频大小重试结果无效")
            return {**self.projections.detail("job:" + result["jobId"]), "jobId": result["jobId"]}
        if job["kind"] == "presentation_observe":
            try:
                metadata = json.loads(job.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                metadata = None
            if (
                job.get("target_type") != "presentation_observation"
                or not isinstance(job.get("target_id"), str)
                or not job["target_id"]
                or not isinstance(metadata, dict)
                or metadata.get("observationId") != job["target_id"]
            ):
                raise ValueError("展示观察任务缺少可重试目标")
            if self.retry_presentation is None:
                raise ValueError("展示观察重试服务不可用")
            result = self.retry_presentation(job["target_id"])
            new_job = result.get("job") if isinstance(result, dict) else None
            if not isinstance(new_job, dict) or not isinstance(new_job.get("id"), str):
                raise ValueError("展示观察重试结果无效")
            return self.projections.detail(f"job:{new_job['id']}")
        return self.projections._job_item(self.store.retry(stored_id))

    def cancel(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            task = self.tasks.cancel(job_id.removeprefix("media:"))
            return self.projections.media.item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业不可直接取消")
        return self.projections._job_item(self.store.request_cancel(job_id.removeprefix("job:")))

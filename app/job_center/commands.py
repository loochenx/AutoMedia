"""Explicit job commands, independent of PipelineEngine and query assembly."""

from __future__ import annotations

from collections.abc import Callable
import sqlite3
from typing import Any, Dict, Protocol

from app.pipeline_store import PipelineStore, iso
from .constants import JOB_HISTORY_VISIBLE_SQL, PIPELINE_VISIBLE_SQL, is_resolved_job_history
from .store import JobStore


class MediaProjection(Protocol):
    def item(self, task: dict, include_transfer: bool = False) -> dict: ...


class JobProjections(Protocol):
    conn: sqlite3.Connection

    def detail(self, job_id: str) -> dict: ...
    @property
    def media(self) -> MediaProjection: ...
    def _job_item(self, row: dict) -> dict: ...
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
        retry_video_size: Callable[[str], dict] | None = None,
    ):
        if tasks.conn is not conn or store.conn is not conn or projections.conn is not conn:
            raise ValueError("job_commands_connection_mismatch")
        self.conn, self.tasks, self.store, self.projections = conn, tasks, store, projections
        self.retry_media = retry_media
        self.retry_video_size = retry_video_size

    def clear_completed(self) -> dict:
        return self.store.clear_completed()

    def clear_failed(self) -> dict:
        return self.store.clear_failed()

    def mark_notifications_read(self) -> Dict[str, Any]:
        return self._acknowledge_notifications(clear=False)

    def clear_notifications(self) -> Dict[str, Any]:
        return self._acknowledge_notifications(clear=True)

    def _acknowledge_notifications(self, *, clear: bool) -> Dict[str, Any]:
        # Use the latest recorded failure so a subsequent failure can still appear.
        column = "cleared_before" if clear else "read_before"
        clear_assignment = ", cleared_before = (SELECT stamp FROM newest)" if clear else ""
        with self.conn:
            self.conn.execute(
                f"""WITH newest AS MATERIALIZED (
                        SELECT MAX(updated_at) AS stamp FROM (
                            SELECT updated_at FROM job_run WHERE state='failed' AND ({JOB_HISTORY_VISIBLE_SQL})
                            UNION ALL
                            SELECT task.updated_at FROM pipeline_task task
                             WHERE task.state='failed' AND {PIPELINE_VISIBLE_SQL}
                        )
                    )
                    UPDATE notification_read_state
                       SET read_before=MAX(COALESCE(read_before,''), (SELECT stamp FROM newest)),
                           updated_at=?{clear_assignment}
                     WHERE id=1 AND (SELECT stamp FROM newest) > COALESCE({column},'')""",
                (iso(),),
            )
        read_before = self.conn.execute("SELECT read_before FROM notification_read_state WHERE id=1").fetchone()[0]
        return {"unread": self.projections._unread_count(read_before), "readBefore": read_before}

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
        if job.get("retired_at"):
            raise ValueError("这条作业已退役，仅供查阅")
        if is_resolved_job_history(self.conn, job):
            raise ValueError("该频道之后已同步成功；这条历史作业无需重试")
        if job["kind"] == "emby_sync":
            raise ValueError("旧 Emby 作业已保留，请扫描本地资产")
        if job["kind"] == "presentation_observe":
            raise ValueError("展示识别功能已停用")
        if job["kind"] == "temp_import_run":
            raise ValueError("请从人工入库页面重新核对扫描范围")
        if job["kind"] == "strm_video_sizes":
            if self.retry_video_size is None:
                raise ValueError("视频大小重试服务不可用")
            result = self.retry_video_size(stored_id)
            if not isinstance(result, dict) or not isinstance(result.get("jobId"), str):
                raise ValueError("视频大小重试结果无效")
            return {**self.projections.detail("job:" + result["jobId"]), "jobId": result["jobId"]}
        return self.projections._job_item(self.store.retry(stored_id))

    def cancel(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            task = self.tasks.cancel(job_id.removeprefix("media:"))
            return self.projections.media.item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业不可直接取消")
        return self.projections._job_item(self.store.request_cancel(job_id.removeprefix("job:")))

"""Persistence for the unified job queue: enqueue, lease, events, retry."""

import json
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import Any, Dict, Iterable, Iterator, List, Optional

from app.config import DEFAULT_JOB_RETENTION_DAYS
from app.pipeline_store import iso, utcnow
from app.repositories import require_drive_for_binding, write_transaction

from .constants import (
    DISMISSIBLE_FAILURE_SQL,
    JOB_HISTORY_VISIBLE_SQL,
    JOB_RETAIN_RECOVERY_PROOF_SQL,
    LANE_KINDS,
    MODULES,
    PIPELINE_VISIBLE_SQL,
    TERMINAL_STATES,
    _CancelledAtCheckpoint,
    _json,
    _safe,
)


class JobStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def _enqueue_transaction(self, commit: bool) -> Iterator[None]:
        """An enqueue joins its owner's transaction without publishing it."""
        if not commit:
            yield
        elif not self.conn.in_transaction:
            with write_transaction(self.conn):
                yield
        else:
            # Keep job + initial event atomic if their caller handles a local
            # enqueue failure and continues its broader transaction.
            savepoint = f"job_enqueue_{uuid.uuid4().hex}"
            self.conn.execute(f"SAVEPOINT {savepoint}")
            try:
                yield
            except BaseException:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise
            else:
                self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")

    def _check_drive_bindings(self, kind: str, metadata: dict) -> None:
        if kind == "strm_video_sizes":
            for drive_id in metadata.get("credentials", {}):
                require_drive_for_binding(self.conn, drive_id)
        elif kind in {"strm_generate", "temp_organize", "temp_import_apply"}:
            drive_id = (metadata.get("inventoryContext") or {}).get("driveId")
            bound_drive = metadata.get("executionDriveId")
            if drive_id:
                require_drive_for_binding(self.conn, drive_id)
            if bound_drive and bound_drive != drive_id:
                require_drive_for_binding(self.conn, bound_drive)

    def bind_inventory_drive(self, job_id: str, drive_id: str) -> None:
        # Selection may have preceded a concurrent delete. Take the same write
        # lock as deletion before recording which account the worker will use.
        with write_transaction(self.conn):
            require_drive_for_binding(self.conn, drive_id)
            updated = self.conn.execute(
                """UPDATE job_run SET metadata_json=json_set(metadata_json,'$.executionDriveId',?)
                   WHERE id=? AND state IN ('queued','running') AND cancel_requested=0
                     AND (json_extract(metadata_json,'$.executionDriveId') IS NULL
                          OR json_extract(metadata_json,'$.executionDriveId')=?)""",
                (drive_id, job_id, drive_id),
            )
            if not updated.rowcount:
                if self.cancelled(job_id):
                    raise _CancelledAtCheckpoint()
                raise ValueError("作业已停止或绑定的云盘已变化，请重新创建作业")

    def enqueue(
        self,
        *,
        module: str,
        kind: str,
        title: str,
        source: str,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        mode: Optional[str] = None,
        priority: int = 50,
        metadata: Optional[Dict[str, Any]] = None,
        progress_total: Optional[int] = None,
        progress_unit: Optional[str] = None,
        indeterminate: bool = False,
        commit: bool = True,
    ) -> Dict[str, Any]:
        if module not in MODULES:
            raise ValueError("invalid job module")
        dedupe_key = ":".join(
            part or "-" for part in (kind, target_type, target_id, mode)
        )
        existing = self.conn.execute(
            """SELECT * FROM job_run WHERE dedupe_key = ?
               AND state IN ('queued', 'running', 'waiting_user', 'waiting_retry')
               LIMIT 1""",
            (dedupe_key,),
        ).fetchone()
        if existing:
            return {"job": dict(existing), "deduplicated": True}
        job_id = str(uuid.uuid4())
        now = iso()
        try:
            with self._enqueue_transaction(commit):
                self._check_drive_bindings(kind, metadata or {})
                self.conn.execute(
                    """INSERT INTO job_run
                       (id, module, kind, title, source, target_type, target_id,
                        mode, dedupe_key, state, priority, stage, progress_total,
                        progress_unit, progress_indeterminate, metadata_json,
                        next_run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, 'queued',
                               ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job_id, module, kind, title, source, target_type, target_id,
                        mode, dedupe_key, int(priority), progress_total,
                        progress_unit, int(indeterminate),
                        json.dumps(metadata or {}, ensure_ascii=False),
                        now, now, now,
                    ),
                )
                self._event_locked(
                    job_id, None, "queued", "queued", "作业已进入统一任务队列"
                )
        except sqlite3.IntegrityError:
            existing = self.conn.execute(
                """SELECT * FROM job_run WHERE dedupe_key = ?
                   AND state IN ('queued', 'running', 'waiting_user', 'waiting_retry')
                   LIMIT 1""",
                (dedupe_key,),
            ).fetchone()
            if not existing:
                raise
            return {"job": dict(existing), "deduplicated": True}
        return {"job": self.get(job_id), "deduplicated": False}

    def get(self, job_id: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM job_run WHERE id = ?", (job_id,)
        ).fetchone()
        if not row:
            raise KeyError(job_id)
        return dict(row)

    def recent_for_target(
        self, kind: str, target_id: str, limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """The newest jobs of one kind aimed at one thing, newest first.

        ``idx_job_run_kind_created`` is exactly this shape: v55 put kind and
        created_at in the index and left target_id out on the grounds that it
        only ever narrows within a kind, which is what happens here.
        """

        return [
            dict(row) for row in self.conn.execute(
                """SELECT * FROM job_run
                     WHERE kind = ? AND target_id = ?
                     ORDER BY created_at DESC
                     LIMIT ?""",
                (kind, target_id, max(1, int(limit))),
            ).fetchall()
        ]

    def acquire(self, lease_seconds: int = 300) -> Optional[Dict[str, Any]]:
        return self.acquire_for_lane(None, lease_seconds)

    def acquire_for_lane(
        self, lane: Optional[str], lease_seconds: int = 300,
    ) -> Optional[Dict[str, Any]]:
        now = iso()
        clauses = [
            "state IN ('queued', 'waiting_retry')",
            "(next_run_at IS NULL OR next_run_at <= ?)",
            "(lease_until IS NULL OR lease_until <= ?)",
        ]
        params: List[Any] = [now, now]
        if lane:
            kinds = sorted(LANE_KINDS[lane])
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        # Waiting jobs gain one priority point every five minutes, capped at
        # 30 points. Manual work remains first, while old scheduled work cannot
        # starve forever behind repeated manual submissions.
        order = (
            "(priority - MIN(30, CAST(MAX(0, "
            "(julianday(?) - julianday(created_at)) * 1440 / 5) AS INTEGER)))"
        )
        row = self.conn.execute(
            f"SELECT * FROM job_run WHERE {' AND '.join(clauses)} "
            f"ORDER BY {order}, created_at LIMIT 1",
            (*params, now),
        ).fetchone()
        if not row:
            return None
        lease = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            changed = self.conn.execute(
                """UPDATE job_run SET state = 'running', stage = 'starting',
                   started_at = COALESCE(started_at, ?), updated_at = ?,
                   lease_until = ?, attempt_count = attempt_count + 1
                   WHERE id = ? AND state IN ('queued', 'waiting_retry')
                     AND (lease_until IS NULL OR lease_until <= ?)""",
                (now, now, lease, row["id"], now),
            )
            if changed.rowcount:
                self._event_locked(
                    row["id"], row["state"], "running", "starting", "作业开始执行"
                )
        return self.get(row["id"]) if changed.rowcount else None

    def progress(
        self,
        job_id: str,
        stage: str,
        detail: str,
        current: Optional[int] = None,
        total: Optional[int] = None,
        *,
        indeterminate: Optional[bool] = None,
    ) -> Dict[str, Any]:
        job = self.get(job_id)
        fields: Dict[str, Any] = {
            "stage": stage,
            "updated_at": iso(),
            "lease_until": iso(utcnow() + timedelta(minutes=5)),
        }
        if current is not None:
            fields["progress_current"] = max(0, int(current))
        if total is not None:
            fields["progress_total"] = max(0, int(total))
        if indeterminate is not None:
            fields["progress_indeterminate"] = int(indeterminate)
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE job_run SET {columns} WHERE id = ?",
                (*fields.values(), job_id),
            )
            self._event_locked(
                job_id, job["state"], job["state"], stage, detail,
                current, total,
            )
        return self.get(job_id)

    def update_metadata(self, job_id: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """Persist resumable, non-secret worker state in the job row."""
        with self.conn:
            self.conn.execute(
                """UPDATE job_run SET metadata_json = ?, updated_at = ?,
                           lease_until = ? WHERE id = ?""",
                (
                    json.dumps(metadata, ensure_ascii=False), iso(),
                    iso(utcnow() + timedelta(minutes=5)), job_id,
                ),
            )
        return self.get(job_id)

    def finish(
        self,
        job_id: str,
        state: str,
        detail: str,
        *,
        failure_code: Optional[str] = None,
        failure_detail: Optional[str] = None,
        next_run_at: Optional[str] = None,
        stage: Optional[str] = None,
    ) -> Dict[str, Any]:
        if state not in TERMINAL_STATES | {"waiting_user", "waiting_retry"}:
            raise ValueError("invalid terminal state")
        job = self.get(job_id)
        now = iso()
        completed = now if state in TERMINAL_STATES else None
        final_stage = stage or (
            job.get("stage")
            if state in {"failed", "waiting_user", "waiting_retry"}
            else state
        )
        with write_transaction(self.conn):
            self.conn.execute(
                """UPDATE job_run SET state = ?, stage = ?, failure_code = ?,
                   failure_detail = ?, next_run_at = ?, lease_until = NULL,
                   updated_at = ?, completed_at = ?,
                   progress_current = CASE
                     WHEN ? = 'succeeded' AND progress_total IS NOT NULL
                     THEN progress_total ELSE progress_current END
                   WHERE id = ?""",
                (
                    state, final_stage, failure_code, _safe(failure_detail),
                    next_run_at, now, completed, state, job_id,
                ),
            )
            self._event_locked(
                job_id, job["state"], state, state, _safe(detail)
            )
        return self.get(job_id)

    def defer(self, job_id: str, stage: str, detail: str, next_run_at: str) -> Dict[str, Any]:
        """Yield a successful bounded batch without presenting it as a retry."""
        job = self.get(job_id)
        with self.conn:
            self.conn.execute(
                """UPDATE job_run SET state = 'queued', stage = ?, next_run_at = ?,
                   lease_until = NULL, failure_code = NULL, failure_detail = NULL,
                   updated_at = ? WHERE id = ?""",
                (stage, next_run_at, iso(), job_id),
            )
            self._event_locked(job_id, job["state"], "queued", stage, detail)
        return self.get(job_id)

    def supersede_legacy_recent_indexes(self, extractor_version: str) -> int:
        """Retire the active or most recent obsolete parser run, preserving its audit trail."""
        rows = self.conn.execute(
            """SELECT id, metadata_json, state FROM job_run
               WHERE kind = 'telegram_recent_index'
                 AND state IN ('queued', 'running', 'waiting_user', 'waiting_retry')"""
        ).fetchall()
        # A bounded import can have been marked successful before a parser bug
        # was diagnosed.  Replace that *latest* obsolete result once as well,
        # otherwise deployment would never schedule the requested clean rescan.
        # Do not revisit an already superseded record or a later v2 run.
        if not rows:
            latest = self.conn.execute(
                """SELECT id, metadata_json, state FROM job_run
                   WHERE kind = 'telegram_recent_index' AND stage != 'superseded'
                   ORDER BY created_at DESC LIMIT 1"""
            ).fetchone()
            if latest and _json(latest["metadata_json"]).get("extractorVersion") != extractor_version:
                rows = [latest]
        replaced = 0
        now = iso()
        with self.conn:
            for row in rows:
                metadata = _json(row["metadata_json"])
                if metadata.get("extractorVersion") == extractor_version:
                    continue
                self.conn.execute(
                    """UPDATE job_run SET state = 'cancelled', stage = 'superseded',
                       cancel_requested = 1, next_run_at = NULL, lease_until = NULL,
                       completed_at = ?, updated_at = ? WHERE id = ?""",
                    (now, now, row["id"]),
                )
                self._event_locked(
                    row["id"], row["state"], "cancelled", "superseded",
                    "已被 Telegram 链接提取规则修复替代，历史进度与事件已保留",
                )
                replaced += 1
        return replaced

    def request_cancel(self, job_id: str) -> Dict[str, Any]:
        with write_transaction(self.conn):
            job = self.get(job_id)
            if job["state"] == "queued":
                return self.finish(job_id, "cancelled", "排队作业已取消")
            if job["state"] not in {"running", "waiting_retry", "waiting_user"}:
                raise ValueError("当前状态不可取消")
            if job["state"] in {"waiting_retry", "waiting_user"}:
                return self.finish(job_id, "cancelled", "作业已取消")
            self.conn.execute(
                "UPDATE job_run SET cancel_requested = 1, updated_at = ? WHERE id = ? AND state = 'running'",
                (iso(), job_id),
            )
            self._event_locked(
                job_id, job["state"], job["state"], job.get("stage"),
                "已请求取消，将在下一个安全检查点停止",
            )
            return self.get(job_id)

    def cancel_queued_for_subscription(self, subscription_id: str, *, commit: bool = True) -> int:
        """Cancel work that has not started as part of a subscription command."""
        with self.conn if commit else nullcontext():
            rows = self.conn.execute(
                """SELECT id,state,stage FROM job_run WHERE target_type='subscription' AND target_id=?
                   AND state IN ('queued','waiting_retry','waiting_user')""", (subscription_id,),
            ).fetchall()
            now = iso()
            for row in rows:
                self.conn.execute(
                    """UPDATE job_run SET state='cancelled',stage='cancelled',cancel_requested=1,
                       lease_until=NULL,next_run_at=NULL,completed_at=?,updated_at=? WHERE id=?""",
                    (now, now, row["id"]),
                )
                self._event_locked(row["id"], row["state"], "cancelled", "cancelled", "播放器取消订阅，未执行作业已取消")
        return len(rows)

    def retry(self, job_id: str) -> Dict[str, Any]:
        try:
            with write_transaction(self.conn):
                job = self.get(job_id)
                if job.get("retired_at"):
                    raise ValueError("这条作业已退役，仅供查阅")
                if job["state"] != "failed":
                    raise ValueError("仅失败作业可以重试")
                active = self.conn.execute(
                    """SELECT id FROM job_run WHERE dedupe_key = ? AND id != ?
                       AND state IN ('queued', 'running', 'waiting_user', 'waiting_retry')
                       LIMIT 1""",
                    (job["dedupe_key"], job_id),
                ).fetchone()
                if active:
                    raise ValueError("同类作业已在运行或排队，请等待完成")
                now = iso()
                metadata = job["metadata_json"]
                if job["kind"] == "subscription_reconcile" and job.get("failure_code") == "tmdb_season_unavailable":
                    metadata = json.dumps({**_json(metadata), "seasonRetryAttempts": 0}, ensure_ascii=False)
                if job["kind"] == "temp_import_apply":
                    metadata = json.dumps({**_json(metadata), "moveCursor": 0}, ensure_ascii=False)
                self._check_drive_bindings(job["kind"], _json(metadata))
                self.conn.execute(
                    """UPDATE job_run SET state = 'queued', stage = 'queued',
                       failure_code = NULL, failure_detail = NULL,
                       cancel_requested = 0, next_run_at = ?, lease_until = NULL,
                       completed_at = NULL, history_hidden_at = NULL, updated_at = ?, metadata_json = ? WHERE id = ? AND state = 'failed'""",
                    (now, now, metadata, job_id),
                )
                self._event_locked(
                    job_id, "failed", "queued", "queued", "从失败阶段重新排队"
                )
        except sqlite3.IntegrityError as exc:
            # Another request may have queued the same target after the check.
            raise ValueError("同类作业已在运行或排队，请等待完成") from exc
        return self.get(job_id)

    def cancelled(self, job_id: str) -> bool:
        return bool(self.get(job_id).get("cancel_requested"))

    def relate(
        self,
        job_id: str,
        item_type: str,
        item_id: str,
        relation_type: str,
        title: Optional[str] = None,
    ) -> None:
        with write_transaction(self.conn):
            self.conn.execute(
                """INSERT OR IGNORE INTO job_relation
                   (job_id, item_type, item_id, relation_type, title, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (job_id, item_type, item_id, relation_type, _safe(title), iso()),
            )

    def events(self, job_id: str) -> List[Dict[str, Any]]:
        return [
            dict(row) for row in self.conn.execute(
                "SELECT * FROM job_event WHERE job_id = ? ORDER BY created_at",
                (job_id,),
            ).fetchall()
        ]

    def relations(self, job_id: str) -> List[Dict[str, Any]]:
        return [
            dict(row) for row in self.conn.execute(
                """SELECT * FROM job_relation WHERE job_id = ?
                   ORDER BY relation_type, created_at""",
                (job_id,),
            ).fetchall()
        ]

    def clear_subscription_history(
        self,
        subscription_id: str,
        *,
        keep_job_id: str,
        pipeline_task_ids: Iterable[str],
    ) -> Dict[str, int]:
        """Remove prior job history for one subscription only.

        The currently running restart job remains as the new history root.
        Resource fetch records are intentionally retained because they are a
        shared local cache and can belong to more than one subscription.
        """
        task_ids = [str(item) for item in pipeline_task_ids]
        previous_jobs = self.conn.execute(
            """SELECT COUNT(*) FROM job_run
               WHERE target_type = 'subscription' AND target_id = ? AND id != ? AND history_hidden_at IS NULL""",
            (subscription_id, keep_job_id),
        ).fetchone()[0]
        relation_count = 0
        if task_ids:
            placeholders = ",".join("?" for _ in task_ids)
            relation_count = self.conn.execute(
                f"""SELECT COUNT(*) FROM job_relation
                    WHERE item_type = 'pipeline_task' AND item_id IN ({placeholders})""",
                task_ids,
            ).fetchone()[0]
        with self.conn:
            if task_ids:
                self.conn.execute(
                    f"""DELETE FROM job_relation
                        WHERE item_type = 'pipeline_task' AND item_id IN ({placeholders})""",
                    task_ids,
                )
            retained=self._retained_history_sql()
            self.conn.execute(
                f"""UPDATE job_run SET history_hidden_at=? WHERE target_type='subscription' AND target_id=? AND id!=? AND ({retained})""",
                (iso(),subscription_id,keep_job_id),
            )
            self.conn.execute(
                f"""DELETE FROM job_run
                   WHERE target_type = 'subscription' AND target_id = ? AND id != ? AND NOT ({retained})""",
                (subscription_id, keep_job_id),
            )
        return {"jobs": int(previous_jobs), "relations": int(relation_count)}

    def recover(self) -> int:
        now = iso()
        rows = self.conn.execute(
            "SELECT id FROM job_run WHERE state = 'running'"
        ).fetchall()
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """UPDATE job_run SET state = 'queued', stage = 'recovered',
                       lease_until = NULL, next_run_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (now, now, row["id"]),
                )
                self._event_locked(
                    row["id"], "running", "queued", "recovered",
                    "服务重启后已恢复到安全执行边界",
                )
        return len(rows)

    def compact_queued_automatic(self) -> int:
        """Keep the newest queued automatic job for each dedupe target."""
        rows = self.conn.execute(
            """SELECT id, dedupe_key, created_at FROM job_run
               WHERE state IN ('queued', 'waiting_retry')
                 AND source NOT IN ('manual', 'user')
               ORDER BY dedupe_key, created_at DESC"""
        ).fetchall()
        seen: set[str] = set()
        compacted = 0
        now = iso()
        with self.conn:
            for row in rows:
                key = str(row["dedupe_key"] or "")
                if key not in seen:
                    seen.add(key)
                    continue
                changed = self.conn.execute(
                    """UPDATE job_run SET state='cancelled', stage='coalesced',
                       failure_code='coalesced', failure_detail='重复自动作业已合并',
                       lease_until=NULL, next_run_at=NULL, updated_at=?, completed_at=?
                       WHERE id=? AND state IN ('queued','waiting_retry')""",
                    (now, now, row["id"]),
                )
                if changed.rowcount:
                    self._event_locked(
                        row["id"], "queued", "cancelled", "coalesced",
                        "重复自动作业已合并，保留最新作业",
                    )
                    compacted += changed.rowcount
        return compacted

    @staticmethod
    def _retained_history_sql() -> str:
        return f"""kind IN ('temp_import_run','temp_import_apply') OR (kind='share_cherry_pick' AND EXISTS(
            SELECT 1 FROM episode_manual_pack_scan scan JOIN episode_manual_source_scope source ON source.scan_job_id=scan.job_id
            WHERE scan.job_id=job_run.id)) OR {JOB_RETAIN_RECOVERY_PROOF_SQL}"""

    def _clear_history(self, states: tuple[str, ...], cutoff: Optional[str] = None) -> int:
        """Keep recovery evidence even after its jobs are removed from the UI."""
        placeholders = ",".join("?" for _ in states)
        where = f"state IN ({placeholders}) AND ({JOB_HISTORY_VISIBLE_SQL})"
        params: tuple = states
        if cutoff is not None:
            where += " AND completed_at < ?"
            params = (*params, cutoff)
        retained = self._retained_history_sql()
        count = int(self.conn.execute(f"SELECT COUNT(*) FROM job_run WHERE {where}", params).fetchone()[0])
        self.conn.execute(
            f"UPDATE job_run SET history_hidden_at=? WHERE {where} AND ({retained})",
            (iso(), *params),
        )
        self.conn.execute(f"DELETE FROM job_run WHERE {where} AND NOT ({retained})", params)
        return count

    def prune(self, days: int = DEFAULT_JOB_RETENTION_DAYS) -> int:
        """删掉过了保留期的作业记录。``days == 0`` 表示永久保留，一行不删。

        只碰 succeeded / cancelled：失败的作业是还没人处理完的事，由
        ``clear_failed`` 在人读过之后单独清。
        """
        if days <= 0:
            return 0
        cutoff = iso(utcnow() - timedelta(days=days))
        with self.conn:
            return self._clear_history(("succeeded", "cancelled"), cutoff)

    def clear_failed(self) -> Dict[str, Any]:
        """Clear history but retain unresolved transfer and file decisions.

        Keep media task rows, events and delivery/retry facts unchanged. Only
        task-center visibility is cleared; a later update makes it visible again.
        """
        with self.conn:
            deleted = self._clear_history(("failed",))
            hidden = self.conn.execute(
                f"""INSERT INTO job_center_media_dismissal(task_id, task_updated_at, cleared_at)
                    SELECT task.id, task.updated_at, ? FROM pipeline_task task
                     WHERE {DISMISSIBLE_FAILURE_SQL} AND {PIPELINE_VISIBLE_SQL}
                    ON CONFLICT(task_id) DO UPDATE SET
                      task_updated_at=excluded.task_updated_at, cleared_at=excluded.cleared_at""",
                (iso(),),
            ).rowcount
        return {"deletedJobs": int(deleted), "hiddenMediaTasks": int(hidden)}

    def clear_completed(self) -> Dict[str, Any]:
        """Remove terminal unified jobs and advance the media read-model watermark.

        Media pipeline rows are business history and must remain available to
        subscriptions and media details.  The read model uses the watermark
        to hide terminal rows from the task center without deleting them.
        """
        # Serialize concurrent clears before reading either the existing
        # watermark or job history. Each receipt counts only its own changes.
        with write_transaction(self.conn):
            previous = self.conn.execute(
                "SELECT media_cleared_before FROM job_center_clear_state WHERE id = 1"
            ).fetchone()
            lower = (previous[0] if previous else None) or ""
            cleared_at = max(lower, iso())
            job_count = self._clear_history(("succeeded", "cancelled"))
            media_count = int(self.conn.execute(
                f"""SELECT COUNT(*) FROM pipeline_task task
                   WHERE task.state IN ('adopted', 'cancelled', 'completed')
                     AND {PIPELINE_VISIBLE_SQL}
                     AND COALESCE(task.completed_at, task.updated_at) <= ?""",
                (cleared_at,),
            ).fetchone()[0])
            self.conn.execute(
                """UPDATE job_center_clear_state
                   SET media_cleared_before = ?, updated_at = ?
                   WHERE id = 1""",
                (cleared_at, cleared_at),
            )
        return {
            "deletedJobs": job_count,
            "hiddenMediaTasks": media_count,
            "clearedAt": cleared_at,
        }

    def _event_locked(
        self,
        job_id: str,
        from_state: Optional[str],
        to_state: Optional[str],
        stage: Optional[str],
        detail: Optional[str],
        current: Optional[int] = None,
        total: Optional[int] = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO job_event
               (id, job_id, stage, from_state, to_state, detail,
                progress_current, progress_total, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()), job_id, stage, from_state, to_state,
                _safe(detail), current, total, iso(),
            ),
        )


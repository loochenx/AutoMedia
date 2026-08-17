import asyncio
import base64
import json
import logging
import sqlite3
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from app.pipeline_store import iso, utcnow
from app.domain import transfer_label, transfer_type_for_url
from app.security import redact_sensitive
from app.services.pan115 import (
    Pan115AccessCodeError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
)
from app.services.pansou import PansouSearchError


logger = logging.getLogger("job_center")

ACTIVE_STATES = {"queued", "running", "waiting_user", "waiting_retry"}
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
MODULES = ("media", "resources", "sync", "system")
FUNCTIONS = ("search", "transfer", "organize", "strm", "emby", "sync", "system")
LANES = ("system", "resources", "sync")
LANE_KINDS = {
    "system": {"subscription_reconcile", "subscription_restart", "batch_retry"},
    "resources": {
        "resource_prewarm", "subscription_resource_refresh", "pansou_search",
        "resource_link_check", "resource_permanent_recheck",
    },
    "sync": {
        "emby_sync", "telegram_sync", "telegram_recent_index",
        "telegram_access_code_backfill", "telegram_access_code_reconcile",
        "telegram_index_clear",
    },
}
# Telegram can occasionally wait indefinitely while Telethon reconnects.  A
# bounded child operation is required because JobCenter intentionally has one
# worker; otherwise a single channel blocks Emby sync and subscription
# reconciliation behind it.
TELEGRAM_SYNC_TIMEOUT_SECONDS = 120
FUNCTION_LABELS = {
    "search": "检索",
    "transfer": "转存",
    "organize": "整理",
    "strm": "STRM",
    "emby": "Emby 入库",
    "sync": "同步与索引",
    "system": "系统作业",
}
STATE_ORDER = {
    "waiting_user": 0,
    "failed": 1,
    "running": 2,
    "queued": 3,
    "waiting_retry": 4,
    "succeeded": 5,
    "cancelled": 6,
}

PIPELINE_STAGE_INDEX = {
    "pending_search": 0,
    "searching": 1,
    "waiting_resource": 2,
    "awaiting_selection": 3,
    "pending_transfer": 4,
    "transferring": 5,
    "pending_organize": 6,
    "organizing": 7,
    "pending_strm": 8,
    "generating_strm": 9,
    "pending_emby": 10,
    "awaiting_emby": 11,
    "completed": 12,
}

PIPELINE_FUNCTIONS = {
    "pending_search": "search",
    "searching": "search",
    "waiting_resource": "search",
    "awaiting_selection": "search",
    "pending_transfer": "transfer",
    "transferring": "transfer",
    "pending_organize": "organize",
    "organizing": "organize",
    "pending_strm": "strm",
    "generating_strm": "strm",
    "pending_emby": "emby",
    "awaiting_emby": "emby",
    "completed": "emby",
}

STAGE_FUNCTIONS = {
    "search": "search", "searching": "search", "pending_search": "search",
    "reconcile": "search", "fetch": "search",
    "transfer": "transfer", "transferring": "transfer", "pending_transfer": "transfer",
    "organize": "organize", "organizing": "organize", "pending_organize": "organize",
    "strm": "strm", "generating_strm": "strm", "pending_strm": "strm",
    "emby": "emby", "awaiting_emby": "emby", "pending_emby": "emby",
}

PIPELINE_STATE_SQL = """
CASE
  WHEN state = 'failed' THEN 'failed'
  WHEN state IN ('awaiting_selection', 'waiting_resource') THEN 'waiting_user'
  WHEN next_run_at IS NOT NULL THEN 'waiting_retry'
  WHEN state IN (
    'searching', 'transferring', 'organizing',
    'generating_strm', 'awaiting_emby'
  ) OR lease_until IS NOT NULL THEN 'running'
  WHEN state IN ('completed', 'cancelled') THEN state
  ELSE 'queued'
END
"""

PIPELINE_FUNCTION_SQL = """
CASE
  WHEN state = 'completed' THEN 'emby'
  WHEN state = 'failed' AND failure_stage IN ('transfer', 'transferring', 'pending_transfer') THEN 'transfer'
  WHEN state = 'failed' AND failure_stage IN ('organize', 'organizing', 'pending_organize') THEN 'organize'
  WHEN state = 'failed' AND failure_stage IN ('strm', 'generating_strm', 'pending_strm') THEN 'strm'
  WHEN state = 'failed' AND failure_stage IN ('emby', 'awaiting_emby', 'pending_emby') THEN 'emby'
  WHEN state = 'failed' AND failure_stage IN ('search', 'searching', 'pending_search', 'reconcile') THEN 'search'
  WHEN state = 'cancelled' AND last_event_stage IN ('transfer', 'transferring') THEN 'transfer'
  WHEN state = 'cancelled' AND last_event_stage IN ('organize', 'organizing') THEN 'organize'
  WHEN state = 'cancelled' AND last_event_stage IN ('strm', 'generating_strm') THEN 'strm'
  WHEN state = 'cancelled' AND last_event_stage IN ('emby', 'awaiting_emby') THEN 'emby'
  WHEN state = 'cancelled' AND last_event_stage IN ('search', 'searching', 'reconcile') THEN 'search'
  WHEN state = 'failed' OR state = 'cancelled' THEN 'search'
  ELSE CASE state
    WHEN 'pending_transfer' THEN 'transfer'
    WHEN 'transferring' THEN 'transfer'
    WHEN 'pending_organize' THEN 'organize'
    WHEN 'organizing' THEN 'organize'
    WHEN 'pending_strm' THEN 'strm'
    WHEN 'generating_strm' THEN 'strm'
    WHEN 'pending_emby' THEN 'emby'
    WHEN 'awaiting_emby' THEN 'emby'
    ELSE 'search'
  END
END
"""


def _json(value: Optional[str]) -> Dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _safe(value: Any) -> Optional[str]:
    if value is None:
        return None
    return redact_sensitive(str(value))[:2000]


class JobStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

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
            with self.conn:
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
    ) -> Dict[str, Any]:
        if state not in TERMINAL_STATES | {"waiting_user", "waiting_retry"}:
            raise ValueError("invalid terminal state")
        job = self.get(job_id)
        now = iso()
        completed = now if state in TERMINAL_STATES else None
        final_stage = (
            job.get("stage")
            if state in {"failed", "waiting_user", "waiting_retry"}
            else state
        )
        with self.conn:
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
        job = self.get(job_id)
        if job["state"] == "queued":
            return self.finish(job_id, "cancelled", "排队作业已取消")
        if job["state"] not in {"running", "waiting_retry", "waiting_user"}:
            raise ValueError("当前状态不可取消")
        if job["state"] in {"waiting_retry", "waiting_user"}:
            return self.finish(job_id, "cancelled", "作业已取消")
        with self.conn:
            self.conn.execute(
                "UPDATE job_run SET cancel_requested = 1, updated_at = ? WHERE id = ?",
                (iso(), job_id),
            )
            self._event_locked(
                job_id, job["state"], job["state"], job.get("stage"),
                "已请求取消，将在下一个安全检查点停止",
            )
        return self.get(job_id)

    def retry(self, job_id: str) -> Dict[str, Any]:
        job = self.get(job_id)
        if job["state"] != "failed":
            raise ValueError("仅失败作业可以重试")
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE job_run SET state = 'queued', stage = 'queued',
                   failure_code = NULL, failure_detail = NULL,
                   cancel_requested = 0, next_run_at = ?, lease_until = NULL,
                   completed_at = NULL, updated_at = ? WHERE id = ?""",
                (now, now, job_id),
            )
            self._event_locked(
                job_id, "failed", "queued", "queued", "从失败阶段重新排队"
            )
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
        with self.conn:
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
               WHERE target_type = 'subscription' AND target_id = ? AND id != ?""",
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
            self.conn.execute(
                """DELETE FROM job_run
                   WHERE target_type = 'subscription' AND target_id = ? AND id != ?""",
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

    def prune(self) -> int:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            return self.conn.execute(
                """DELETE FROM job_run WHERE state IN ('succeeded', 'cancelled')
                   AND completed_at < ?""",
                (cutoff,),
            ).rowcount

    def clear_completed(self) -> Dict[str, Any]:
        """Remove terminal unified jobs and advance the media read-model watermark.

        Media pipeline rows are business history and must remain available to
        subscriptions and media details.  The read model uses the watermark
        to hide terminal rows from the task center without deleting them.
        """
        cleared_at = iso()
        with self.conn:
            job_count = int(self.conn.execute(
                """SELECT COUNT(*) FROM job_run
                   WHERE state IN ('succeeded', 'cancelled')"""
            ).fetchone()[0])
            media_count = int(self.conn.execute(
                """SELECT COUNT(*) FROM pipeline_task
                   WHERE state IN ('completed', 'cancelled')
                     AND COALESCE(completed_at, updated_at) <= ?""",
                (cleared_at,),
            ).fetchone()[0])
            self.conn.execute(
                """DELETE FROM job_run
                   WHERE state IN ('succeeded', 'cancelled')"""
            )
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


class JobCenter:
    def __init__(self, conn: sqlite3.Connection, pipeline: Any, telegram: Any):
        self.conn = conn
        self.pipeline = pipeline
        self.telegram = telegram
        self.store = JobStore(conn)
        self.worker_task: Optional[asyncio.Task] = None
        self.worker_tasks: Dict[str, List[asyncio.Task]] = {}
        self._pansou_lock = asyncio.Lock()
        self._telegram_lock = asyncio.Lock()
        self.closed = False

    def start(self) -> None:
        if any(not task.done() for tasks in self.worker_tasks.values() for task in tasks):
            return
        recover_sync_jobs = getattr(self.telegram, "recover_sync_jobs", None)
        if callable(recover_sync_jobs):
            recovered_sync = recover_sync_jobs()
            if recovered_sync:
                logger.info("Recovered %s Telegram sync child jobs", recovered_sync)
        replaced = self.store.supersede_legacy_recent_indexes("v2")
        recovered = self.store.recover()
        compacted = self.store.compact_queued_automatic()
        if recovered:
            logger.info("Recovered %s unified jobs", recovered)
        if compacted:
            logger.info("Coalesced %s duplicate automatic jobs", compacted)
        self.closed = False
        self.worker_tasks = {
            "system": [asyncio.create_task(self._worker("system"), name="job-system")],
            "resources": [asyncio.create_task(self._worker("resources"), name="job-resources")],
            # Emby and Telegram are independent integrations. Two slots keep a
            # large Telegram import from delaying the local media snapshot.
            "sync": [
                asyncio.create_task(self._worker("sync"), name="job-sync-1"),
                asyncio.create_task(self._worker("sync"), name="job-sync-2"),
            ],
        }
        # Compatibility for readiness checks and older callers.
        self.worker_task = self.worker_tasks["system"][0]
        if replaced:
            self.enqueue_telegram_recent_index("migration")
            logger.info("Queued a clean Telegram recent index after replacing %s legacy jobs", replaced)

    async def stop(self) -> None:
        self.closed = True
        tasks = [task for group in self.worker_tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.worker_tasks = {}
        self.worker_task = None

    def enqueue_emby_sync(self, source: str = "manual", force: bool = True) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="sync", kind="emby_sync", title="Emby 媒体库同步",
            source=source, target_type="media_library", target_id="all",
            mode="force" if force else "incremental",
            priority=20 if source == "manual" else 50,
            metadata={"force": bool(force)}, progress_total=4, progress_unit="阶段",
        ))

    def enqueue_reconcile(
        self, subscription_id: Optional[str] = None, source: str = "manual",
        sync_emby: bool = False, prewarm_after_reconcile: bool = False,
    ) -> Dict[str, Any]:
        title = "全部订阅缺集核对" if not subscription_id else "订阅缺集核对"
        return self._public(self.store.enqueue(
            module="system", kind="subscription_reconcile", title=title,
            source=source, target_type="subscription",
            target_id=subscription_id or "all",
            mode="with_emby" if sync_emby else "reconcile",
            priority=20 if source == "manual" else 50,
            metadata={
                "syncEmby": bool(sync_emby),
                "prewarmAfterReconcile": bool(prewarm_after_reconcile),
            },
            progress_unit="订阅", indeterminate=True,
        ))

    def enqueue_prewarm(
        self, subscription_id: str, source: str = "manual",
        reason: str = "manual", force: bool = True,
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="resources", kind="resource_prewarm", title="资源预热",
            source=source, target_type="subscription", target_id=subscription_id,
            mode=reason, priority=20 if source == "manual" else 80,
            metadata={"reason": reason, "force": bool(force)},
            progress_unit="查询", indeterminate=True,
        ))

    def enqueue_subscription_restart(
        self, subscription_id: str, source: str = "manual",
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="system", kind="subscription_restart",
            title="重新执行订阅流程", source=source,
            target_type="subscription", target_id=subscription_id,
            mode="full", priority=20 if source == "manual" else 50,
            metadata={"forcePansou": True}, progress_total=4,
            progress_unit="阶段",
        ))

    def enqueue_resource_refresh(
        self, source: str = "scheduled",
    ) -> Dict[str, Any]:
        """Create the single, budgeted refresh owner for all subscriptions."""

        return self._public(self.store.enqueue(
            module="resources", kind="subscription_resource_refresh",
            title="PanSou 订阅资源刷新", source=source,
            target_type="subscription_refresh", target_id="eligible",
            # The dedupe key intentionally stays identical for scheduled and
            # manual invocations so a click cannot create a concurrent sweep.
            mode="conditional", priority=20 if source == "manual" else 80,
            metadata={"ignoreTiming": source == "manual", "queryLimit": 20},
            progress_total=20, progress_unit="查询",
        ))

    def enqueue_resource_search(
        self,
        task_id: str,
        query: str,
        media_kind: str,
        season: int,
        source: str = "subscription",
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="resources",
            kind="pansou_search",
            title=f"PanSou 检索 · {query}",
            source=source,
            target_type="pipeline_task",
            target_id=task_id,
            mode=f"{media_kind}:S{int(season or 0)}:{query}",
            priority=10 if source == "manual" else 60,
            metadata={
                "query": query,
                "mediaKind": media_kind,
                "season": int(season or 0),
                "taskId": task_id,
            },
            progress_total=1,
            progress_unit="查询",
        ))

    def enqueue_telegram_sync(
        self, channel_id: str, mode: str, source: str = "manual",
    ) -> Dict[str, Any]:
        if mode == "recent_full":
            return self.enqueue_telegram_recent_index(source, channel_id)
        title = {
            "backfill": "Telegram 30 天回溯",
        }.get(mode, "Telegram 增量同步")
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_sync", title=title, source=source,
            target_type="telegram_channel", target_id=channel_id, mode=mode,
            priority=20 if source == "manual" else 50,
            metadata={"mode": mode}, progress_unit="消息", indeterminate=True,
        ))

    def enqueue_telegram_recent_index(
        self, source: str = "manual", channel_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        since_at = iso(utcnow() - timedelta(days=30))
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_recent_index",
            title=("Telegram 近 30 天全部 115 资源入库" if not channel_id
                   else "Telegram 近 30 天 115 资源入库"),
            source=source, target_type="telegram_channel", target_id=channel_id or "enabled",
            mode="recent_30d", priority=30 if source == "manual" else 60,
            metadata={
                "sinceAt": since_at,
                "channelId": channel_id,
                "extractorVersion": "v2",
            },
            progress_unit="消息", indeterminate=True,
        ))

    def enqueue_telegram_access_code_backfill(
        self, source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_backfill_candidates()
        result = self.store.enqueue(
            module="sync", kind="telegram_access_code_backfill",
            title="Telegram 缺失访问码回补", source=source,
            target_type="telegram_access_code", target_id="all",
            mode="existing_origins", priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"], "cursor": 0,
                "missingOrigins": candidates["missingOrigins"],
                "recoverableMessages": candidates["recoverableMessages"],
                "processed": 0, "recovered": 0, "noCode": 0,
                "unavailable": 0, "failed": 0,
            },
            progress_total=candidates["recoverableMessages"], progress_unit="消息",
        )
        payload = self._public(result)
        payload.update({
            "missingOrigins": candidates["missingOrigins"],
            "recoverableMessages": candidates["recoverableMessages"],
        })
        return payload

    def enqueue_telegram_access_code_reconcile(
        self, source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_reconcile_candidates()
        result = self.store.enqueue(
            module="sync", kind="telegram_access_code_reconcile",
            title="Telegram 多网盘访问码复核", source=source,
            target_type="telegram_access_code", target_id="all",
            mode="existing_origins", priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"], "cursor": 0,
                "originCount": candidates["originCount"],
                "messageCount": candidates["messageCount"],
                "processed": 0, "corrected": 0, "cleared": 0,
                "review": 0, "unavailable": 0, "failed": 0,
            },
            progress_total=candidates["messageCount"], progress_unit="消息",
        )
        payload = self._public(result)
        payload.update({
            "originCount": candidates["originCount"],
            "messageCount": candidates["messageCount"],
        })
        return payload

    def enqueue_index_clear(
        self, channel_id: Optional[str], source: str = "manual"
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_index_clear",
            title="Telegram 频道索引清理", source=source,
            target_type="telegram_channel", target_id=channel_id or "all",
            priority=20, metadata={}, progress_total=1, progress_unit="项",
        ))

    def enqueue_batch_retry(
        self, task_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in task_ids))[:100]
        key = ",".join(sorted(unique))
        return self._public(self.store.enqueue(
            module="system", kind="batch_retry", title="批量重试媒体任务",
            source=source, target_type="pipeline_batch",
            target_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty",
            priority=20, metadata={"taskIds": unique},
            progress_total=len(unique), progress_unit="任务",
        ))

    def enqueue_resource_check(
        self,
        resource_ids: Iterable[str],
        *,
        force: bool = False,
        source: str = "manual",
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:50]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(self.store.enqueue(
            module="resources", kind="resource_link_check",
            title="资源链接检测", source=source,
            target_type="resource_batch", target_id=target,
            mode="force" if force else "cached", priority=20,
            metadata={"resourceIds": unique, "force": bool(force)},
            progress_total=len(unique), progress_unit="资源",
        ))

    def enqueue_permanent_recheck(
        self, resource_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:20]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(self.store.enqueue(
            module="resources", kind="resource_permanent_recheck",
            title="永久失效资源复核", source=source,
            target_type="resource_batch", target_id=target,
            mode="pansou_then_pan115", priority=20,
            metadata={"resourceIds": unique},
            progress_total=len(unique), progress_unit="资源",
        ))

    def enqueue_automation(self, automation_id: str, source: str) -> Dict[str, Any]:
        if automation_id == "emby.sync":
            return self.enqueue_emby_sync(source, force=True)
        if automation_id == "subscription.reconcile":
            return self.enqueue_reconcile(None, source, sync_emby=True)
        if automation_id == "resource.refresh":
            return self.enqueue_resource_refresh(source)
        raise KeyError(automation_id)

    async def _worker(self, lane: Optional[str] = None) -> None:
        while not self.closed:
            job = self.store.acquire_for_lane(lane)
            if not job:
                self.store.prune()
                await asyncio.sleep(1)
                continue
            try:
                await self._execute(job)
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(job["id"], "succeeded", "作业执行完成")
            except _CancelledAtCheckpoint:
                continue
            except _JobDeferred:
                continue
            except asyncio.CancelledError:
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(
                        job["id"], "waiting_retry", "服务正在停止，作业稍后继续",
                        next_run_at=iso(utcnow() + timedelta(seconds=5)),
                    )
                raise
            except Exception as exc:
                logger.exception("Unified job %s failed", job["id"])
                self.store.finish(
                    job["id"], "failed", "作业执行失败",
                    failure_code=getattr(exc, "code", type(exc).__name__.lower()),
                    failure_detail=str(exc),
                )

    async def _execute(self, job: Dict[str, Any]) -> None:
        handlers = {
            "emby_sync": self._emby_sync,
            "subscription_reconcile": self._reconcile,
            "subscription_restart": self._restart_subscription,
            "resource_prewarm": self._prewarm,
            "subscription_resource_refresh": self._resource_refresh,
            "pansou_search": self._pansou_search,
            "telegram_sync": self._telegram_sync,
            "telegram_recent_index": self._telegram_recent_index,
            "telegram_access_code_backfill": self._telegram_access_code_backfill,
            "telegram_access_code_reconcile": self._telegram_access_code_reconcile,
            "telegram_index_clear": self._index_clear,
            "batch_retry": self._batch_retry,
            "resource_link_check": self._resource_link_check,
            "resource_permanent_recheck": self._resource_permanent_recheck,
        }
        handler = handlers.get(job["kind"])
        if not handler:
            raise RuntimeError("不支持的作业类型")
        # Subscription restart also performs a PanSou refresh. Keep all
        # PanSou callers behind one process-level lock even though they live
        # in different logical queues.
        pansou_kinds = {
            "resource_prewarm", "subscription_resource_refresh", "pansou_search",
            "resource_link_check", "resource_permanent_recheck", "subscription_restart",
        }
        if job["kind"] in pansou_kinds:
            async with self._pansou_lock:
                await handler(job)
        elif job["kind"] in {
            "telegram_sync", "telegram_recent_index", "telegram_access_code_backfill",
            "telegram_access_code_reconcile",
            "telegram_index_clear",
        }:
            async with self._telegram_lock:
                await handler(job)
        else:
            await handler(job)

    async def _telegram_recent_index(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        since_at = str(metadata.get("sinceAt") or iso(utcnow() - timedelta(days=30)))
        try:
            self.telegram.prepare_recent_index(job["id"], since_at, metadata.get("channelId"))
            self._checkpoint(job["id"])
            result = await self.telegram.process_recent_index_chunk(
                job["id"], cancel_check=lambda: self.store.cancelled(job["id"]),
            )
        except ValueError as exc:
            if str(exc) == "Telegram 用户账号未登录":
                self.store.finish(
                    job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后将继续",
                    failure_code="telegram_not_authorized", failure_detail=str(exc),
                )
                raise _JobDeferred() from None
            raise

        for channel in result.get("channels", []):
            self.store.relate(
                job["id"], "telegram_recent_index", str(channel["id"]), "blocking",
                str(channel.get("title") or "Telegram 频道"),
            )
        if self.store.cancelled(job["id"]):
            self.telegram.cancel_recent_index(job["id"])
            self.store.finish(job["id"], "cancelled", "Telegram 索引已在安全批次边界停止")
            raise _JobDeferred()
        classified = {"bindings": 0}
        if int(result.get("chunkResourceCount") or 0):
            # This is local classification only.  It refreshes waiting task
            # candidates but never issues PanSou, 115, or Emby requests.
            classified = self.pipeline.classify_collected_resources()
        processed = int(result.get("processedCount") or 0)
        resources = int(result.get("resourceCount") or 0)
        unique = int(result.get("uniqueResourceCount") or 0)
        if result.get("state") == "failed":
            raise RuntimeError("Telegram 近 30 天索引有频道连续失败")
        if result.get("state") == "cancelled":
            self.store.finish(job["id"], "cancelled", "Telegram 索引已取消")
            raise _JobDeferred()
        if result.get("state") == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(
                utcnow() + timedelta(seconds=30)
            ))
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 索引遇到临时错误，稍后重试",
                failure_code="telegram_temporary_error", next_run_at=next_run_at,
            )
            raise _JobDeferred()
        if result.get("state") == "completed":
            self.store.progress(
                job["id"], "classify",
                f"近 30 天索引完成：{processed} 条消息，{resources} 个链接，新增 {unique} 个资源"
                + (f"，已关联 {classified['bindings']} 个订阅资源" if classified.get("bindings") else ""),
                processed, processed, indeterminate=False,
            )
            return

        next_runs = [
            str(channel["nextRunAt"]) for channel in result.get("channels", [])
            if channel.get("nextRunAt")
        ]
        next_run_at = min(next_runs) if next_runs else iso(
            utcnow() + timedelta(seconds=2)
        )
        self.store.progress(
            job["id"], "index",
            f"已处理 {processed} 条消息，收集 {resources} 个 115 链接，新增 {unique} 个资源",
            processed, None, indeterminate=True,
        )
        self.store.defer(
            job["id"], "index", "已安全处理一批消息，排队继续读取",
            next_run_at,
        )
        raise _JobDeferred()

    async def _telegram_access_code_backfill(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({"cursor": next_cursor, **stats})
            self.store.update_metadata(job["id"], metadata)
            self.store.progress(
                job["id"], "read", "正在回读 Telegram 原消息",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.telegram.process_access_code_backfill(
            items, cursor, checkpoint,
            cancel_check=lambda: self.store.cancelled(job["id"]),
        )
        metadata.update({
            "cursor": int(result.get("cursor") or cursor),
            "processed": int(result.get("processed") or metadata.get("processed") or 0),
            "recovered": int(result.get("recovered") or metadata.get("recovered") or 0),
            "noCode": int(result.get("noCode") or metadata.get("noCode") or 0),
            "unavailable": int(result.get("unavailable") or metadata.get("unavailable") or 0),
            "failed": int(result.get("failed") or metadata.get("failed") or 0),
        })
        self.store.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.store.cancelled(job["id"]):
            self.store.finish(job["id"], "cancelled", "访问码回补已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.store.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5)))
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续回补",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=next_run_at,
            )
            raise _JobDeferred()
        self.store.progress(
            job["id"], "complete",
            f"访问码回补完成：恢复 {metadata['recovered']} 个，"
            f"原消息无访问码 {metadata['noCode']} 个，不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def _telegram_access_code_reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({"cursor": next_cursor, **stats})
            self.store.update_metadata(job["id"], metadata)
            self.store.progress(
                job["id"], "read", "正在复核 Telegram 多网盘访问码",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.telegram.process_access_code_reconcile(
            items, cursor, checkpoint,
            cancel_check=lambda: self.store.cancelled(job["id"]),
        )
        for key in ("processed", "corrected", "cleared", "review", "unavailable", "failed"):
            metadata[key] = int(result.get(key) or metadata.get(key) or 0)
        metadata["cursor"] = int(result.get("cursor") or cursor)
        self.store.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.store.cancelled(job["id"]):
            self.store.finish(job["id"], "cancelled", "访问码复核已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.store.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续复核",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5))),
            )
            raise _JobDeferred()
        self.store.progress(
            job["id"], "complete",
            f"访问码复核完成：修正 {metadata['corrected']} 个，"
            f"清除串码 {metadata['cleared']} 个，待确认 {metadata['review']} 个，"
            f"原消息不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def _pansou_search(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        result = self.pipeline.resources.schedule_fetch(
            "pansou",
            str(metadata.get("query") or ""),
            str(metadata.get("mediaKind") or "tv"),
            int(metadata.get("season") or 0),
            priority=int(job.get("priority") or 50),
            reason="task_missing",
            task_id=metadata.get("taskId"),
        )
        child = result.get("jobId")
        if not child:
            self.store.progress(
                job["id"], "cache", "资源查询已命中缓存", 1, 1
            )
            return
        self.store.relate(
            job["id"], "resource_fetch", child, "blocking", job["title"]
        )
        while True:
            self._checkpoint(job["id"])
            row = self.conn.execute(
                "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                (child,),
            ).fetchone()
            if not row:
                raise RuntimeError("资源查询子记录不存在")
            if row["state"] == "completed":
                if row["error_code"]:
                    raise RuntimeError("PanSou 查询失败或受到限流")
                self.store.progress(
                    job["id"], "fetch", "PanSou 查询完成", 1, 1
                )
                return
            await self.pipeline._process_resource_fetch()
            await asyncio.sleep(0.2)

    async def _emby_sync(self, job: Dict[str, Any]) -> None:
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "connect", "连接媒体服务器", 1, 4)
        self.store.progress(job["id"], "fetch", "拉取 Emby 媒体数据", 2, 4)
        result = await self.pipeline.sync_library_and_prewarm(
            force=bool(_json(job["metadata_json"]).get("force"))
        )
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "snapshot", "写入本地媒体快照", 3, 4)
        self.store.progress(
            job["id"], "missing", "完成缺集计算并调度预热", 4, 4
        )
        if isinstance(result, dict):
            for fetch_id in self._recent_resource_jobs(job["started_at"]):
                self.store.relate(
                    job["id"], "resource_fetch", fetch_id, "related",
                    "新缺集资源预热",
                )

    async def _reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        if metadata.get("syncEmby"):
            self.store.progress(
                job["id"], "sync_emby", "先更新 Emby 快照", 0, None,
                indeterminate=True,
            )
            await self.pipeline.sync_library_and_prewarm(force=True)
            self._checkpoint(job["id"])
        subscriptions = [
            item for item in self.pipeline.subscription_repo.fetch_all()
            if item.get("enabled")
            and (job["target_id"] == "all" or item["id"] == job["target_id"])
        ]
        total = len(subscriptions)
        self.store.progress(
            job["id"], "reconcile", "开始计算缺失内容", 0, total,
            indeterminate=False,
        )
        for index, subscription in enumerate(subscriptions, 1):
            self._checkpoint(job["id"])
            await self._reconcile_subscription(job, subscription)
            if metadata.get("prewarmAfterReconcile"):
                prewarm = self.enqueue_prewarm(
                    subscription["id"], "subscription", "subscription_initial",
                    force=False,
                )
                self.store.relate(
                    job["id"], "job_run", prewarm["jobId"], "related",
                    "订阅创建后的条件资源预热",
                )
            self.store.progress(
                job["id"], "reconcile",
                f"已核对 {subscription['title']}", index, total,
            )

    async def _restart_subscription(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all()
                if item["id"] == job["target_id"] and item.get("enabled")
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在或已暂停")
        # A pipeline task may be in the middle of a 115/STRM safe section.
        # Do not clear rows beneath it; the restart will resume shortly after
        # the worker releases its lease.
        if self.pipeline.store.has_unsafe_activity(subscription["id"]):
            self.store.finish(
                job["id"], "waiting_retry", "等待当前媒体任务到达安全边界",
                failure_code="subscription_reset_busy",
                next_run_at=iso(utcnow() + timedelta(seconds=10)),
            )
            raise _JobDeferred()

        self.store.progress(job["id"], "reset", "清除当前订阅的历史记录", 1, 4)
        pipeline_history = self.pipeline.store.clear_subscription_history(subscription["id"])
        job_history = self.store.clear_subscription_history(
            subscription["id"], keep_job_id=job["id"],
            pipeline_task_ids=pipeline_history["taskIds"],
        )
        self.store.progress(
            job["id"], "reset",
            f"已清除 {pipeline_history['tasks']} 个任务、{pipeline_history['candidates']} 个候选和 {job_history['jobs']} 条作业记录",
            1, 4,
        )
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "sync_emby", "同步 Emby 媒体库", 2, 4)
        # This intentionally avoids sync_library_and_prewarm(), which may
        # enqueue resource work for unrelated subscriptions.
        await self.pipeline.library_sync.sync_all(force=True)
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "reconcile", "核对订阅缺失内容", 3, 4)
        await self._reconcile_subscription(job, subscription)
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "prewarm", "强制刷新 PanSou 资源", 4, 4)
        await self._run_prewarm(
            job, subscription, force=True, reason="manual_restart",
        )

    async def _reconcile_subscription(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
    ) -> None:
        before = {
            row["id"] for row in self.pipeline.store.list_tasks(
                subscription_id=subscription["id"], limit=500
            )
        }
        await self.pipeline.reconcile_subscription(subscription)
        after = self.pipeline.store.list_tasks(
            subscription_id=subscription["id"], limit=500
        )
        for task in after:
            if task["id"] not in before:
                self.store.relate(
                    job["id"], "pipeline_task", task["id"], "related",
                    self._pipeline_title(task),
                )

    async def _prewarm(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all()
                if item["id"] == job["target_id"]
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在")
        metadata = _json(job["metadata_json"])
        await self._run_prewarm(
            job, subscription, force=bool(metadata.get("force", True)),
            reason=str(metadata.get("reason") or "manual"),
        )

    async def _run_prewarm(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool,
        reason: str,
    ) -> None:
        before = set(self._recent_resource_jobs(None))
        self.store.progress(
            job["id"], "schedule", "生成标题和季度查询", 0, None,
            indeterminate=True,
        )
        self.pipeline.prewarm_subscription(
            subscription, priority=20,
            reason=reason, force=force,
        )
        children = [
            item for item in self._recent_resource_jobs(job["started_at"])
            if item not in before
        ]
        for child in children:
            self.store.relate(
                job["id"], "resource_fetch", child, "blocking", "PanSou 查询"
            )
        total = len(children)
        if not total:
            self._record_resource_refresh(
                subscription["id"], result="cached" if not force else "manual_cached",
                skip_reason=None, job_id=job["id"], evaluated=True, started=True,
                completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
            self.store.progress(
                job["id"], "cache",
                "资源库已有可用资源或查询已命中本地缓存" if not force else "资源查询已命中本地缓存",
                1, 1,
                indeterminate=False,
            )
            return
        self._record_resource_refresh(
            subscription["id"], result="running", job_id=job["id"],
            evaluated=True, started=True,
        )
        while True:
            self._checkpoint(job["id"])
            rows = self.conn.execute(
                f"""SELECT id, state, error_code FROM resource_fetch_job
                    WHERE id IN ({','.join('?' for _ in children)})""",
                children,
            ).fetchall()
            completed = sum(row["state"] == "completed" for row in rows)
            self.store.progress(
                job["id"], "fetch", f"已完成 {completed}/{total} 个资源查询",
                completed, total, indeterminate=False,
            )
            if completed >= total:
                failures = [row for row in rows if row["error_code"]]
                if failures:
                    self._record_resource_refresh(
                        subscription["id"], result="failed", job_id=job["id"],
                        error_code="pansou_unavailable", completed=True,
                    )
                    raise RuntimeError(
                        f"{len(failures)} 个资源查询失败或受到限流"
                    )
                self._record_resource_refresh(
                    subscription["id"], result="queried", job_id=job["id"],
                    completed=True, clear_error=True,
                    next_eligible_at=utcnow() + timedelta(hours=12),
                )
                return
            await self.pipeline._process_resource_fetch()
            await asyncio.sleep(0.2)

    async def _resource_refresh(self, job: Dict[str, Any]) -> None:
        """Run one conservative, serial PanSou refresh sweep.

        Selection and matching remain local.  A query is created immediately
        before it is processed so a 429 or outage can stop the sweep without
        leaving a large pending provider queue behind.
        """

        if not self.pipeline.config.pansouAPIAddress:
            raise RuntimeError("PanSou 未配置，无法执行资源刷新")
        metadata = _json(job["metadata_json"])
        limit = min(20, max(1, int(metadata.get("queryLimit") or 20)))
        candidates = self.pipeline.resource_refresh_candidates(
            ignore_timing=bool(metadata.get("ignoreTiming")),
        )
        self.store.progress(
            job["id"], "select", f"已评估 {len(candidates)} 个可刷新订阅",
            0, None, indeterminate=True,
        )
        external = cache_hits = handled = 0
        exhausted = False
        for subscription in candidates:
            self._checkpoint(job["id"])
            if exhausted:
                self._record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self._record_resource_refresh(
                subscription["id"], result="running", job_id=job["id"],
                evaluated=True, started=True,
            )
            query_count = 0
            for query in self.pipeline.resource_prewarm_queries(subscription):
                self._checkpoint(job["id"])
                cached = self.pipeline.resources.query(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]),
                )
                if cached and cached.get("expires_at") and cached["expires_at"] > iso():
                    cache_hits += 1
                    handled += 1
                    if cached.get("error_code"):
                        self._record_resource_refresh(
                            subscription["id"], result="deferred", job_id=job["id"],
                            error_code=cached["error_code"], evaluated=True,
                            next_eligible_at=utcnow() + timedelta(seconds=(
                                self._query_retry_after(cached.get("expires_at")) or 300
                            )),
                        )
                        self._defer_pansou(
                            job,
                            PansouSearchError(
                                "PanSou 查询仍处于退避期",
                                429 if cached["error_code"] == "rate_limited" else None,
                                self._query_retry_after(cached.get("expires_at")),
                            ),
                        )
                    continue
                if external >= limit:
                    exhausted = True
                    break
                result = self.pipeline.resources.schedule_fetch(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]), priority=80,
                    reason="subscription_refresh", force=False,
                )
                child = result.get("jobId")
                if not child:
                    continue
                self.store.relate(
                    job["id"], "resource_fetch", child, "blocking",
                    f"PanSou · {query['title']}",
                )
                if result.get("externalQuery"):
                    external += 1
                while True:
                    self._checkpoint(job["id"])
                    row = self.conn.execute(
                        "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                        (child,),
                    ).fetchone()
                    if not row:
                        raise RuntimeError("资源查询子记录不存在")
                    if row["state"] == "completed":
                        handled += 1
                        if row["error_code"]:
                            cached_error = self.pipeline.resources.query(
                                "pansou", query["title"], subscription.get("kind") or "tv",
                                int(query["season"]),
                            )
                            self._record_resource_refresh(
                                subscription["id"], result="deferred", job_id=job["id"],
                                error_code=row["error_code"], evaluated=True,
                                next_eligible_at=utcnow() + timedelta(seconds=(
                                    self._query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ) or 300
                                )),
                            )
                            self._defer_pansou(
                                job,
                                PansouSearchError(
                                    "PanSou 查询失败或受到限流",
                                    429 if row["error_code"] == "rate_limited" else None,
                                    self._query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ),
                                ),
                            )
                        break
                    await self.pipeline._process_resource_fetch()
                    await asyncio.sleep(0.2)
                query_count += 1
                self.store.progress(
                    job["id"], "fetch",
                    f"已处理 {external} 次 PanSou 查询，缓存命中 {cache_hits} 次",
                    external, limit, indeterminate=False,
                )
            if exhausted:
                self._record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self._record_resource_refresh(
                subscription["id"],
                result="queried" if query_count else "cached",
                skip_reason=None, job_id=job["id"], completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
        total = max(1, handled)
        self.store.progress(
            job["id"], "complete",
            f"刷新完成：{external} 次 PanSou 查询，{cache_hits} 次缓存命中",
            handled, total, indeterminate=False,
        )

    @staticmethod
    def _query_retry_after(expires_at: Optional[str]) -> Optional[int]:
        if not expires_at:
            return None
        try:
            expires = datetime.fromisoformat(expires_at)
            now = utcnow()
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=now.tzinfo)
            return max(60, int((expires - now).total_seconds()))
        except ValueError:
            return None

    async def _telegram_sync(self, job: Dict[str, Any]) -> None:
        result = self.telegram.enqueue_sync(job["target_id"], job["mode"])
        child = result["id"]
        self.store.relate(
            job["id"], "telegram_sync", child, "blocking", job["title"]
        )
        while True:
            self._checkpoint(job["id"])
            row = self.conn.execute(
                "SELECT * FROM telegram_sync_job WHERE id = ?", (child,)
            ).fetchone()
            if not row:
                raise RuntimeError("Telegram 同步记录不存在")
            if row["state"] == "completed":
                classifier = getattr(self.pipeline, "classify_collected_resources", None)
                classified = classifier() if callable(classifier) else {"bindings": 0}
                event = self.conn.execute(
                    """SELECT message_count FROM telegram_sync_event
                       WHERE channel_id = ? AND kind = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (row["channel_id"], row["mode"]),
                ).fetchone()
                processed = int(event["message_count"]) if event else 0
                self.store.progress(
                    job["id"], "index",
                    "频道消息索引完成" + (
                        f"，已关联 {classified['bindings']} 个资源"
                        if classified["bindings"] else ""
                    ),
                    processed, processed,
                    indeterminate=False,
                )
                return
            if row["state"] == "pending" and row["next_run_at"]:
                try:
                    next_run = datetime.fromisoformat(row["next_run_at"])
                    if next_run.tzinfo is None:
                        next_run = next_run.replace(tzinfo=timezone.utc)
                    if next_run > utcnow():
                        self.store.defer(
                            job["id"], "sync",
                            "Telegram 连接暂时失败，稍后自动重试",
                            row["next_run_at"],
                        )
                        raise _JobDeferred()
                except ValueError:
                    pass
            if row["state"] == "failed":
                code = str(row["failure_code"] or "telegram_sync_failed")
                message = {
                    "session_invalid": "Telegram 登录已失效，请重新登录",
                    "channel_inaccessible": "Telegram 频道不可访问，请检查频道权限",
                }.get(code, "Telegram 频道同步失败，已记录具体错误状态")
                raise _JobExecutionError(code, message)
            self.store.progress(
                job["id"], "sync", "正在串行处理频道消息",
                0, None, indeterminate=True,
            )
            try:
                await asyncio.wait_for(
                    self.telegram.process_one_sync(
                        progress=lambda count: self.store.progress(
                            job["id"], "sync",
                            f"已处理 {count} 条频道消息",
                            count, None, indeterminate=True,
                        ),
                        cancel_check=lambda: self.store.cancelled(job["id"]),
                        job_id=child,
                    ),
                    timeout=TELEGRAM_SYNC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                requeue = getattr(self.telegram, "requeue_sync_job", None)
                if callable(requeue):
                    requeue(
                        child,
                        iso(utcnow() + timedelta(seconds=30)),
                        "telegram_sync_timeout",
                    )
                self.store.defer(
                    job["id"], "sync",
                    "Telegram 同步暂时无响应，已释放队列，稍后继续",
                    iso(utcnow() + timedelta(seconds=30)),
                )
                raise _JobDeferred()
            await asyncio.sleep(0.2)

    async def _index_clear(self, job: Dict[str, Any]) -> None:
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "clear", "清理本地频道索引", 0, 1)
        self.telegram.clear_index(
            None if job["target_id"] == "all" else job["target_id"]
        )
        self.store.progress(job["id"], "clear", "频道索引清理完成", 1, 1)

    async def _batch_retry(self, job: Dict[str, Any]) -> None:
        task_ids = list(_json(job["metadata_json"]).get("taskIds") or [])
        total = len(task_ids)
        errors = 0
        for index, task_id in enumerate(task_ids, 1):
            self._checkpoint(job["id"])
            try:
                task = self.pipeline.store.retry(task_id)
                self.store.relate(
                    job["id"], "pipeline_task", task_id, "related",
                    self._pipeline_title(task),
                )
            except (KeyError, ValueError):
                errors += 1
            self.store.progress(
                job["id"], "retry", f"已处理 {index}/{total} 个媒体任务",
                index, total,
            )
        if errors:
            raise RuntimeError(f"{errors} 个媒体任务无法重试")

    async def _resource_link_check(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        resource_ids = list(metadata.get("resourceIds") or [])
        targets = self.pipeline.resources.resources_for_check(resource_ids)
        unique = {
            target["health_url_hash"]: target
            for target in targets if target.get("origin_id")
        }
        ordered = list(unique.values())
        if metadata.get("force") and ordered:
            marks = ",".join("?" for _ in ordered)
            with self.conn:
                self.conn.execute(
                    f"""DELETE FROM resource_link_health
                        WHERE url_hash IN ({marks})""",
                    [target["health_url_hash"] for target in ordered],
                )
        total = len(ordered)
        self.store.progress(
            job["id"], "link_check", "准备检测资源链接", 0, total,
            indeterminate=False,
        )
        try:
            for offset in range(0, total, 100):
                self._checkpoint(job["id"])
                chunk = ordered[offset:offset + 100]
                await self.pipeline._pansou_check([
                    {
                        "url": target["share_url"],
                        "_access_code": target.get("access_code"),
                        "url_hash": target["health_url_hash"],
                    }
                    for target in chunk
                ])
                current = min(offset + len(chunk), total)
                self.store.progress(
                    job["id"], "link_check",
                    f"已检测 {current}/{total} 个链接",
                    current, total, indeterminate=False,
                )
        except PansouSearchError as exc:
            self._defer_pansou(job, exc)
        seen_resources = set()
        for target in ordered:
            resource_id = target["resource_id"]
            if resource_id in seen_resources:
                continue
            seen_resources.add(resource_id)
            self.pipeline.resources.add_validation_event(
                resource_id, "pansou_check", "completed",
                detail="PanSou 链接检测完成", job_id=job["id"],
            )
            self.store.relate(
                job["id"], "resource_item", resource_id, "related", "资源链接"
            )

    async def _resource_permanent_recheck(self, job: Dict[str, Any]) -> None:
        resource_ids = list(_json(job["metadata_json"]).get("resourceIds") or [])
        rows = self.pipeline.resources.resources_for_check(
            resource_ids, permanent_only=True
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["resource_id"], []).append(row)
        total = len(resource_ids)
        completed = 0
        for resource_id in resource_ids:
            self._checkpoint(job["id"])
            variants = grouped.get(resource_id, [])
            if not variants:
                completed += 1
                self.store.progress(
                    job["id"], "recheck",
                    f"已跳过 {completed}/{total} 个非永久失效资源",
                    completed, total,
                )
                continue
            candidates = []
            seen_codes = set()
            for variant in variants:
                code = variant.get("access_code") or ""
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                candidates.append(variant)
                if len(candidates) >= 3:
                    break
            with self.conn:
                marks = ",".join("?" for _ in candidates)
                if candidates:
                    self.conn.execute(
                        f"""DELETE FROM resource_link_health
                            WHERE url_hash IN ({marks})""",
                        [item["health_url_hash"] for item in candidates],
                    )
            self.store.progress(
                job["id"], "pansou_recheck",
                f"正在通过 PanSou 预检第 {completed + 1}/{total} 个资源",
                completed, total,
            )
            try:
                health = await self.pipeline._pansou_check([
                    {
                        "url": item["share_url"],
                        "_access_code": item.get("access_code"),
                        "url_hash": item["health_url_hash"],
                    }
                    for item in candidates
                ])
            except PansouSearchError as exc:
                self._defer_pansou(job, exc)
            eligible = [
                item for item in candidates
                if (
                    health.get(item["health_url_hash"], {}).get("state") == "ok"
                    or (
                        health.get(item["health_url_hash"], {}).get("state") == "locked"
                        and bool(item.get("access_code"))
                    )
                )
            ]
            if not eligible:
                self.pipeline.resources.record_recheck(
                    resource_id, "pansou_blocked",
                    "PanSou 未确认链接可用，未请求 115", job["id"],
                )
                completed += 1
                self.store.progress(
                    job["id"], "pansou_recheck",
                    f"已复核 {completed}/{total} 个资源",
                    completed, total,
                )
                continue
            _, client = self.pipeline._default_drive()
            restored = False
            explicit_invalid: Optional[Pan115ShareInvalidError] = None
            for candidate in eligible:
                self._checkpoint(job["id"])
                self.store.progress(
                    job["id"], "pan115_recheck",
                    "PanSou 已通过，正在执行 115 只读验证",
                    completed, total,
                )
                try:
                    await client.validate_share(candidate["health_url"])
                    self.pipeline.resources.restore_share(
                        resource_id, "115 只读验证确认分享可访问", job["id"]
                    )
                    restored = True
                    break
                except Pan115AccessCodeError as exc:
                    if candidate.get("origin_id"):
                        self.pipeline.resources.mark_origin_access_error(
                            candidate["origin_id"], str(exc)
                        )
                    self.pipeline.resources.record_recheck(
                        resource_id, "access_code_invalid", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115ShareInvalidError as exc:
                    explicit_invalid = exc
                    break
                except Pan115ShareUncertainError as exc:
                    self.pipeline.resources.record_recheck(
                        resource_id, "uncertain", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115CircuitOpenError as exc:
                    self.store.finish(
                        job["id"], "waiting_retry", "115 风控保护开启，稍后继续复核",
                        failure_code="pan115_circuit_open",
                        failure_detail=str(exc),
                        next_run_at=iso(
                            utcnow() + timedelta(seconds=exc.retry_after)
                        ),
                    )
                    raise _JobDeferred()
                except Pan115CredentialError:
                    self.pipeline.resources.record_recheck(
                        resource_id, "credential_invalid",
                        "115 凭证失效，未改写永久状态", job["id"],
                    )
                    raise
            if explicit_invalid:
                self.pipeline.resources.mark_share_invalid(
                    variants[0]["share_hash"], explicit_invalid.code,
                    str(explicit_invalid), source="pan115_recheck",
                    job_id=job["id"],
                )
            elif not restored:
                self.pipeline.resources.record_recheck(
                    resource_id, "not_restored",
                    "没有来源通过 115 只读验证，保留永久状态", job["id"],
                )
            self.store.relate(
                job["id"], "resource_item", resource_id, "related", "永久失效资源"
            )
            completed += 1
            self.store.progress(
                job["id"], "pan115_recheck",
                f"已复核 {completed}/{total} 个资源",
                completed, total,
            )

    def _record_resource_refresh(self, subscription_id: str, **values: Any) -> None:
        """Keep legacy unit-test pipelines and optional integrations compatible."""

        recorder = getattr(self.pipeline, "record_resource_refresh", None)
        if callable(recorder):
            recorder(subscription_id, **values)

    def _defer_pansou(
        self, job: Dict[str, Any], exc: PansouSearchError
    ) -> None:
        attempt = int(self.store.get(job["id"]).get("attempt_count") or 1)
        if attempt > 2 or (
            exc.status_code is not None and exc.status_code not in {429, 502, 503, 504}
        ):
            raise exc
        delay = int(exc.retry_after or (300 if attempt == 1 else 1800))
        self.store.finish(
            job["id"], "waiting_retry", "PanSou 暂时不可用，作业稍后重试",
            failure_code="pansou_retry",
            failure_detail=str(exc),
            next_run_at=iso(utcnow() + timedelta(seconds=max(60, delay))),
        )
        raise _JobDeferred()

    def _checkpoint(self, job_id: str) -> None:
        if self.store.cancelled(job_id):
            self.store.finish(job_id, "cancelled", "作业已在安全检查点停止")
            raise _CancelledAtCheckpoint()

    def _recent_resource_jobs(self, since: Optional[str]) -> List[str]:
        if since:
            rows = self.conn.execute(
                "SELECT id FROM resource_fetch_job WHERE created_at >= ?",
                (since,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id FROM resource_fetch_job"
            ).fetchall()
        return [row["id"] for row in rows]

    @staticmethod
    def _pipeline_title(task: Dict[str, Any]) -> str:
        if task.get("media_kind") == "movie":
            return task["title"]
        return (
            f"{task['title']} S{int(task.get('season') or 0):02d}"
            f"E{int(task.get('episode') or 0):02d}"
        )

    @staticmethod
    def _public(result: Dict[str, Any]) -> Dict[str, Any]:
        job = result["job"]
        return {
            "jobId": job["id"],
            "state": job["state"],
            "deduplicated": result["deduplicated"],
        }


class _CancelledAtCheckpoint(Exception):
    pass


class _JobDeferred(Exception):
    pass


class _JobExecutionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class JobReadModel:
    def __init__(self, conn: sqlite3.Connection, pipeline: Any, store: JobStore):
        self.conn = conn
        self.pipeline = pipeline
        self.store = store

    @staticmethod
    def _job_function(module: str) -> str:
        return {
            "resources": "search",
            "sync": "sync",
            "system": "system",
        }.get(module, "system")

    def _pipeline_function(self, task: Dict[str, Any]) -> str:
        row = task
        if "last_event_stage" not in row:
            event = self.conn.execute(
                """SELECT stage FROM pipeline_event
                   WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 1""",
                (task["id"],),
            ).fetchone()
            row = {**task, "last_event_stage": event["stage"] if event else None}
        state = str(row.get("state") or "")
        if state == "failed":
            failure = str(row.get("failure_stage") or "")
            return STAGE_FUNCTIONS.get(failure, "search")
        if state == "cancelled":
            return STAGE_FUNCTIONS.get(str(row.get("last_event_stage") or ""), "search")
        return PIPELINE_FUNCTIONS.get(state, "search")

    @staticmethod
    def _function_label(function: str) -> str:
        return FUNCTION_LABELS.get(function, function)

    def pipeline_function(self, task: Dict[str, Any]) -> str:
        return self._pipeline_function(task)

    def pipeline_function_label(self, task: Dict[str, Any]) -> str:
        return self._function_label(self._pipeline_function(task))

    def summary(self) -> Dict[str, Any]:
        result = {
            module: {
                "queued": 0, "running": 0, "waitingUser": 0,
                "waitingRetry": 0, "failed": 0,
            }
            for module in MODULES
        }
        functions = {
            function: {
                "queued": 0, "running": 0, "waitingUser": 0,
                "waitingRetry": 0, "failed": 0,
            }
            for function in FUNCTIONS
        }
        pipeline_rows = self.conn.execute(
            f"""WITH base AS (
                    SELECT task.*,
                           (SELECT event.stage FROM pipeline_event event
                              WHERE event.task_id = task.id
                              ORDER BY event.created_at DESC, event.id DESC
                              LIMIT 1) AS last_event_stage
                      FROM pipeline_task task
                     WHERE NOT (
                       task.state IN ('completed', 'cancelled')
                       AND COALESCE(task.completed_at, task.updated_at) <= COALESCE(
                         (SELECT media_cleared_before FROM job_center_clear_state WHERE id = 1), ''
                       )
                     )
                ), mapped AS (
                    SELECT base.*,
                           {PIPELINE_STATE_SQL} AS state_group,
                           {PIPELINE_FUNCTION_SQL} AS function_group
                      FROM base
                )
                SELECT state_group, function_group, COUNT(*) AS n
                  FROM mapped
                 GROUP BY state_group, function_group"""
        ).fetchall()
        for row in pipeline_rows:
            key = {
                "waiting_user": "waitingUser",
                "waiting_retry": "waitingRetry",
            }.get(row["state_group"], row["state_group"])
            if key in result["media"]:
                result["media"][key] += int(row["n"])
            if key in functions[row["function_group"]]:
                functions[row["function_group"]][key] += int(row["n"])

        job_rows = self.conn.execute(
            """SELECT module, state, COUNT(*) AS n
                 FROM job_run
                GROUP BY module, state"""
        ).fetchall()
        for row in job_rows:
            if row["module"] not in result:
                continue
            key = {
                "waiting_user": "waitingUser",
                "waiting_retry": "waitingRetry",
            }.get(row["state"], row["state"])
            if key in result[row["module"]]:
                result[row["module"]][key] += int(row["n"])
            function = self._job_function(row["module"])
            if key in functions[function]:
                functions[function][key] += int(row["n"])
        clearable_jobs = int(self.conn.execute(
            """SELECT COUNT(*) FROM job_run
               WHERE state IN ('succeeded', 'cancelled')"""
        ).fetchone()[0])
        clear_state = self.conn.execute(
            "SELECT media_cleared_before FROM job_center_clear_state WHERE id = 1"
        ).fetchone()
        media_clear_before = clear_state["media_cleared_before"] if clear_state else None
        clearable_media = int(self.conn.execute(
            """SELECT COUNT(*) FROM pipeline_task
               WHERE state IN ('completed', 'cancelled')
                 AND COALESCE(completed_at, updated_at) > COALESCE(?, '')""",
            (media_clear_before,),
        ).fetchone()[0])
        return {
            "modules": result,
            "functions": functions,
            "queue": self.queue_summary(),
            "attentionCount": sum(
                values["waitingUser"] + values["failed"]
                for values in result.values()
            ),
            "clearableCount": clearable_jobs + clearable_media,
        }

    def queue_summary(self) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        for lane, kinds in LANE_KINDS.items():
            placeholders = ",".join("?" for _ in kinds)
            rows = self.conn.execute(
                f"""SELECT state, COUNT(*) AS n, MIN(created_at) AS oldest
                    FROM job_run
                   WHERE kind IN ({placeholders})
                     AND state IN ('queued','waiting_retry','running')
                   GROUP BY state""",
                tuple(sorted(kinds)),
            ).fetchall()
            queued = running = 0
            oldest = None
            for row in rows:
                if row["state"] == "running":
                    running += int(row["n"])
                else:
                    queued += int(row["n"])
                    if row["oldest"] and (oldest is None or row["oldest"] < oldest):
                        oldest = row["oldest"]
            wait_seconds = 0
            if oldest:
                try:
                    wait_seconds = max(
                        0, int((utcnow() - datetime.fromisoformat(oldest)).total_seconds())
                    )
                except ValueError:
                    pass
            summary[lane] = {
                "queued": queued,
                "running": running,
                "oldestWaitSeconds": wait_seconds,
            }
        return summary

    def clear_completed(self) -> Dict[str, Any]:
        return self.store.clear_completed()

    def list(
        self,
        module: Optional[str] = None,
        function: Optional[str] = None,
        state: Optional[str] = None,
        source: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        bounded_limit = max(1, min(int(limit), 200))
        if function and function not in FUNCTIONS:
            raise ValueError("任务功能无效")
        cursor_rank, cursor_updated, cursor_id = self._decode_cursor(cursor)
        items: List[Dict[str, Any]] = []
        media_functions = {"search", "transfer", "organize", "strm", "emby"}
        include_media = (
            source in {None, "subscription"}
            and module in {None, "media"}
            and (function is None or function in media_functions)
        )
        if include_media:
            rank_sql = self._state_rank_sql("state_group")
            filters: List[str] = []
            values: List[Any] = []
            if state:
                filters.append("state_group = ?")
                values.append(state)
            if function:
                filters.append("function_group = ?")
                values.append(function)
            if cursor_rank is not None and cursor_updated and cursor_id:
                filters.append(
                    """(state_rank > ? OR (
                         state_rank = ? AND (
                           updated_at < ? OR (
                             updated_at = ? AND ('media:' || id) > ?
                           )
                         )
                       ))"""
                )
                values.extend(
                    (
                        cursor_rank,
                        cursor_rank,
                        cursor_updated,
                        cursor_updated,
                        cursor_id,
                    )
                )
            where = " WHERE " + " AND ".join(filters) if filters else ""
            rows = self.conn.execute(
                f"""WITH base AS (
                      SELECT task.*,
                             (SELECT event.stage FROM pipeline_event event
                                WHERE event.task_id = task.id
                                ORDER BY event.created_at DESC, event.id DESC
                                LIMIT 1) AS last_event_stage
                        FROM pipeline_task task
                       WHERE NOT (
                         task.state IN ('completed', 'cancelled')
                         AND COALESCE(task.completed_at, task.updated_at) <= COALESCE(
                           (SELECT media_cleared_before
                              FROM job_center_clear_state WHERE id = 1), ''
                         )
                       )
                    ), mapped AS (
                      SELECT base.*,
                             {PIPELINE_STATE_SQL} AS state_group,
                             {PIPELINE_FUNCTION_SQL} AS function_group
                        FROM base
                    ),
                    ranked AS (
                      SELECT *, {rank_sql} AS state_rank FROM mapped
                    )
                    SELECT * FROM ranked{where}
                    ORDER BY state_rank, updated_at DESC, id
                    LIMIT ?""",
                (*values, bounded_limit + 1),
            ).fetchall()
            items.extend(self._media_item(dict(row)) for row in rows)

        include_jobs = False
        job_function: Optional[str] = None
        if function:
            include_jobs = function in {"search", "sync", "system"} and module != "media"
            job_function = function
        else:
            include_jobs = module != "media"
        if include_jobs:
            clauses: List[str] = []
            params: List[Any] = []
            if module:
                clauses.append("module = ?")
                params.append(module)
            if job_function:
                clauses.append(
                    "module = ?" if job_function == "search"
                    else "module = ?"
                )
                params.append(
                    "resources" if job_function == "search" else job_function
                )
            if state:
                clauses.append("state = ?")
                params.append(state)
            if source:
                clauses.append("source = ?")
                params.append(source)
            rank_sql = self._state_rank_sql("state")
            if cursor_rank is not None and cursor_updated and cursor_id:
                clauses.append(
                    f"""(({rank_sql}) > ? OR (
                         ({rank_sql}) = ? AND (
                           updated_at < ? OR (
                             updated_at = ? AND ('job:' || id) > ?
                           )
                         )
                       ))"""
                )
                params.extend(
                    (
                        cursor_rank,
                        cursor_rank,
                        cursor_updated,
                        cursor_updated,
                        cursor_id,
                    )
                )
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = self.conn.execute(
                f"""SELECT * FROM job_run{where}
                    ORDER BY {rank_sql}, updated_at DESC, id
                    LIMIT ?""",
                (*params, bounded_limit + 1),
            ).fetchall()
            items.extend(self._job_item(dict(row)) for row in rows)
        items.sort(
            key=lambda item: (
                STATE_ORDER.get(item["state"], 99),
                -(self._timestamp(item.get("updatedAt"))),
            )
        )
        bounded = items[:bounded_limit]
        next_cursor = (
            self._encode_cursor(bounded[-1])
            if len(items) > len(bounded) else None
        )
        return {"items": bounded, "nextCursor": next_cursor}

    @staticmethod
    def _state_rank_sql(column: str) -> str:
        return (
            f"CASE {column} "
            "WHEN 'waiting_user' THEN 0 WHEN 'failed' THEN 1 "
            "WHEN 'running' THEN 2 WHEN 'queued' THEN 3 "
            "WHEN 'waiting_retry' THEN 4 WHEN 'succeeded' THEN 5 "
            "WHEN 'completed' THEN 5 WHEN 'cancelled' THEN 6 ELSE 99 END"
        )

    @staticmethod
    def _encode_cursor(item: Dict[str, Any]) -> str:
        payload = {
            "rank": STATE_ORDER.get(item["state"], 99),
            "updated": item["updatedAt"],
            "id": item["id"],
        }
        return base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode()
        ).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(
        cursor: Optional[str],
    ) -> tuple[Optional[int], Optional[str], Optional[str]]:
        if not cursor:
            return None, None, None
        try:
            payload = json.loads(
                base64.urlsafe_b64decode(
                    cursor + "=" * (-len(cursor) % 4)
                ).decode()
            )
            return (
                int(payload["rank"]),
                str(payload["updated"]),
                str(payload["id"]),
            )
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None, None, None

    def detail(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            return self._media_detail(job_id.removeprefix("media:"))
        if job_id.startswith("resource:"):
            row = self.conn.execute(
                "SELECT * FROM resource_fetch_job WHERE id = ?",
                (job_id.removeprefix("resource:"),),
            ).fetchone()
            if not row:
                raise KeyError(job_id)
            item = self._resource_item(dict(row))
            item.update({"events": [], "children": [], "relatedTasks": []})
            return item
        if job_id.startswith("telegram:"):
            row = self.conn.execute(
                """SELECT job.*, channel.title AS channel_title
                   FROM telegram_sync_job job
                   JOIN telegram_channel channel ON channel.id = job.channel_id
                   WHERE job.id = ?""",
                (job_id.removeprefix("telegram:"),),
            ).fetchone()
            if not row:
                raise KeyError(job_id)
            item = self._telegram_item(dict(row))
            item.update({"events": [], "children": [], "relatedTasks": []})
            return item
        job = self.store.get(job_id.removeprefix("job:"))
        item = self._job_item(job)
        relations = self.store.relations(job["id"])
        children: list[dict] = []
        related: list[dict] = []
        for relation in relations:
            data = {
                "type": relation["item_type"],
                "id": relation["item_id"],
                "title": relation.get("title") or relation["item_id"],
                "relation": relation["relation_type"],
            }
            (children if relation["relation_type"] == "blocking" else related).append(data)
        item.update({
            "events": [self._event_item(event) for event in self.store.events(job["id"])],
            "children": children,
            "relatedTasks": related,
        })
        return item

    def track(self, job_ids: Iterable[str]) -> Dict[str, Any]:
        requested: List[str] = []
        for raw_id in job_ids:
            job_id = str(raw_id).strip()
            if job_id and job_id not in requested:
                requested.append(job_id)
        if len(requested) > 20:
            raise ValueError("单次最多追踪 20 个作业")

        items: List[Dict[str, Any]] = []
        missing: List[str] = []
        supported = ("job:", "media:", "resource:", "telegram:")
        for job_id in requested:
            if not job_id.startswith(supported):
                missing.append(job_id)
                continue
            try:
                detail = self.detail(job_id)
            except KeyError:
                missing.append(job_id)
                continue
            items.append({
                key: value
                for key, value in detail.items()
                if key not in {"events", "children", "relatedTasks"}
            })
        return {"items": items, "missingIds": missing}

    def retry(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            task = self.pipeline.store.retry(job_id.removeprefix("media:"))
            return self._media_item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业请从对应父作业重新执行")
        return self._job_item(self.store.retry(job_id.removeprefix("job:")))

    def cancel(self, job_id: str) -> Dict[str, Any]:
        if job_id.startswith("media:"):
            task = self.pipeline.store.cancel(job_id.removeprefix("media:"))
            return self._media_item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业不可直接取消")
        return self._job_item(
            self.store.request_cancel(job_id.removeprefix("job:"))
        )

    def _job_item(self, row: Dict[str, Any]) -> Dict[str, Any]:
        total = row.get("progress_total")
        current = int(row.get("progress_current") or 0)
        function = self._job_function(str(row.get("module") or "system"))
        progress = {
            "type": (
                "indeterminate" if row.get("progress_indeterminate")
                else "count" if total is not None else "none"
            ),
            "current": current,
            "total": total,
            "unit": row.get("progress_unit"),
            "percent": (
                min(100, round(current * 100 / int(total)))
                if total not in {None, 0} else None
            ),
        }
        return {
            "id": f"job:{row['id']}",
            "module": row["module"],
            "function": function,
            "functionLabel": self._function_label(function),
            "kind": row["kind"],
            "title": row["title"],
            "source": row["source"],
            "state": row["state"],
            "stage": row.get("stage"),
            "progress": progress,
            "createdAt": row["created_at"],
            "startedAt": row.get("started_at"),
            "updatedAt": row["updated_at"],
            "completedAt": row.get("completed_at"),
            "nextRunAt": row.get("next_run_at"),
            "canRetry": row["state"] == "failed",
            "canCancel": row["state"] in ACTIVE_STATES,
            "cancelRequested": bool(row.get("cancel_requested")),
            "error": (
                {
                    "code": row.get("failure_code"),
                    "message": _safe(row.get("failure_detail")),
                }
                if row.get("failure_code") or row.get("failure_detail") else None
            ),
        }

    def _media_items(
        self, state: Optional[str], source: Optional[str]
    ) -> List[Dict[str, Any]]:
        if source and source != "subscription":
            return []
        return [
            item for item in (
                self._media_item(task)
                for task in self.pipeline.store.list_tasks(limit=500)
            )
            if not state or item["state"] == state
        ]

    def _resource_items(
        self, state: Optional[str], source: Optional[str]
    ) -> List[Dict[str, Any]]:
        if source and source not in {"manual", "scheduled", "subscription", "system"}:
            return []
        rows = self.conn.execute(
            """SELECT fetch.* FROM resource_fetch_job fetch
               WHERE NOT EXISTS (
                 SELECT 1 FROM job_relation relation
                 WHERE relation.item_type = 'resource_fetch'
                   AND relation.item_id = fetch.id
               )"""
        ).fetchall()
        result = [self._resource_item(dict(row)) for row in rows]
        return [
            item for item in result
            if (not state or item["state"] == state)
            and (not source or item["source"] == source)
        ]

    def _resource_item(self, row: Dict[str, Any]) -> Dict[str, Any]:
        if row["state"] == "pending":
            state = "waiting_retry" if row.get("next_run_at") and row["next_run_at"] > iso() else "queued"
        elif row["state"] == "running":
            state = "running"
        elif row.get("error_code"):
            state = "failed"
        else:
            state = "succeeded"
        source = (
            "manual" if str(row.get("reason") or "").startswith("manual")
            else "subscription" if "subscription" in str(row.get("reason") or "")
            else "system"
        )
        return {
            "id": f"resource:{row['id']}", "module": "resources",
            "function": "search", "functionLabel": self._function_label("search"),
            "kind": "pansou_search",
            "title": f"PanSou 检索 · {row['query_text']}",
            "source": source, "state": state,
            "stage": "fetch" if state in {"queued", "running", "waiting_retry"} else state,
            "progress": {
                "type": "indeterminate" if state in ACTIVE_STATES else "count",
                "current": 1 if state in TERMINAL_STATES else 0,
                "total": 1, "unit": "查询",
                "percent": 100 if state in TERMINAL_STATES else 0,
            },
            "createdAt": row["created_at"], "startedAt": row.get("created_at"),
            "updatedAt": row["updated_at"], "completedAt": row.get("completed_at"),
            "nextRunAt": row.get("next_run_at"), "canRetry": False,
            "canCancel": False, "cancelRequested": False,
            "error": (
                {"code": row.get("error_code"), "message": "资源查询失败或受到限流"}
                if row.get("error_code") else None
            ),
        }

    def _telegram_items(
        self, state: Optional[str], source: Optional[str]
    ) -> List[Dict[str, Any]]:
        if source and source not in {"manual", "scheduled", "system"}:
            return []
        rows = self.conn.execute(
            """SELECT job.*, channel.title AS channel_title
               FROM telegram_sync_job job
               JOIN telegram_channel channel ON channel.id = job.channel_id
               WHERE NOT EXISTS (
                 SELECT 1 FROM job_relation relation
                 WHERE relation.item_type = 'telegram_sync'
                   AND relation.item_id = job.id
               )"""
        ).fetchall()
        result = [self._telegram_item(dict(row)) for row in rows]
        return [
            item for item in result
            if (not state or item["state"] == state)
            and (not source or item["source"] == source)
        ]

    def _telegram_item(self, row: Dict[str, Any]) -> Dict[str, Any]:
        if row["state"] == "pending":
            state = "waiting_retry" if row.get("next_run_at") and row["next_run_at"] > iso() else "queued"
        elif row["state"] == "running":
            state = "running"
        elif row["state"] == "failed":
            state = "failed"
        else:
            state = "succeeded"
        return {
            "id": f"telegram:{row['id']}", "module": "sync",
            "function": "sync", "functionLabel": self._function_label("sync"),
            "kind": "telegram_sync",
            "title": (
                f"Telegram {'30 天回溯' if row['mode'] == 'backfill' else '增量同步'}"
                f" · {row.get('channel_title') or '频道'}"
            ),
            "source": "system", "state": state, "stage": "sync",
            "progress": {
                "type": "indeterminate" if state in ACTIVE_STATES else "count",
                "current": 1 if state == "succeeded" else 0,
                "total": 1, "unit": "频道",
                "percent": 100 if state == "succeeded" else 0,
            },
            "createdAt": row["created_at"], "startedAt": row.get("created_at"),
            "updatedAt": row["updated_at"], "completedAt": row.get("completed_at"),
            "nextRunAt": row.get("next_run_at"), "canRetry": False,
            "canCancel": False, "cancelRequested": False,
            "error": (
                {"code": "sync_failed", "message": "Telegram 频道同步失败"}
                if state == "failed" else None
            ),
        }

    def _transfer_summary(self, task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        transfer_id = task.get("transfer_job_id")
        if not transfer_id:
            return None
        try:
            transfer = self.pipeline.store.get_transfer(transfer_id)
        except KeyError:
            return None
        submitted_at = transfer.get("submitted_at")
        elapsed = None
        if submitted_at:
            try:
                elapsed = max(0, int((utcnow() - datetime.fromisoformat(submitted_at)).total_seconds()))
            except (TypeError, ValueError):
                elapsed = None
        try:
            related_count = len(self.pipeline.store.tasks_for_transfer(transfer_id))
        except Exception:
            related_count = 1
        try:
            candidate = self.pipeline.store.selected_candidate(task["id"]) or {}
        except Exception:
            candidate = {}
        failure_code = str(transfer.get("failure_code") or "")
        transfer_type = candidate.get("transfer_type") or transfer_type_for_url(candidate.get("url") or "")
        transfer_url = candidate.get("transfer_url") or candidate.get("url")
        return {
            "transferState": transfer.get("receive_phase") or transfer.get("state"),
            "providerState": transfer.get("provider_receive_state"),
            "providerCode": transfer.get("provider_code"),
            "providerReceiveId": transfer.get("provider_receive_id"),
            "providerProgress": transfer.get("provider_progress"),
            "providerMessage": transfer.get("provider_message"),
            "targetDir": transfer.get("target_dir"),
            "elapsedSeconds": elapsed,
            "nextCheckAt": transfer.get("provider_next_check_at") or task.get("next_run_at"),
            "lastReceiveCheckedAt": transfer.get("last_receive_checked_at"),
            "receiveCheckCount": int(transfer.get("receive_check_count") or 0),
            "unconfirmedChecks": int(transfer.get("provider_unconfirmed_checks") or 0),
            "sharedTransfer": related_count > 1,
            "relatedEpisodeCount": related_count,
            "shareUrl": transfer_url if transfer_type == "share" else None,
            "transferUrl": transfer_url,
            "accessCode": candidate.get("access_code") if transfer_type == "share" else None,
            "transferType": transfer_type,
            "transferLabel": candidate.get("transfer_label") or transfer_label(transfer_type),
            "linkCheckApplicable": transfer_type == "share",
            "resourceId": candidate.get("resource_id"),
            "canResubmit": failure_code in {
                "provider_unconfirmed", "duplicate_unresolved",
                "share_receive_rejected", "share_unavailable_uncertain",
            },
        }

    def _media_item(self, task: Dict[str, Any], include_transfer: bool = False) -> Dict[str, Any]:
        pipeline_state = task["state"]
        function = self._pipeline_function(task)
        if pipeline_state == "completed":
            state = "succeeded"
        elif pipeline_state == "failed":
            state = "failed"
        elif pipeline_state == "cancelled":
            state = "cancelled"
        elif pipeline_state in {"awaiting_selection", "waiting_resource"}:
            state = "waiting_user"
        elif task.get("next_run_at"):
            state = "waiting_retry"
        elif task.get("lease_until") or pipeline_state in {
            "searching", "transferring", "organizing",
            "generating_strm", "awaiting_emby",
        }:
            state = "running"
        else:
            state = "queued"
        current = PIPELINE_STAGE_INDEX.get(pipeline_state, 0)
        result = {
            "id": f"media:{task['id']}",
            "module": "media",
            "function": function,
            "functionLabel": self._function_label(function),
            "kind": "media_pipeline",
            "title": JobCenter._pipeline_title(task),
            "source": "subscription",
            "state": state,
            "stage": pipeline_state,
            "pipelineState": pipeline_state,
            "progress": {
                "type": "steps", "current": current, "total": 11,
                "unit": "阶段", "percent": min(100, round(current * 100 / 11)),
            },
            "createdAt": task["created_at"],
            "startedAt": task["created_at"],
            "updatedAt": task["updated_at"],
            "completedAt": task.get("completed_at"),
            "nextRunAt": task.get("next_run_at"),
            "canRetry": bool(task.get("retryable")),
            "canCancel": pipeline_state in {
                "pending_search", "waiting_resource", "awaiting_selection", "pending_transfer", "failed"
            },
            "cancelRequested": False,
            "error": (
                {
                    "code": task.get("failure_code"),
                    "message": _safe(task.get("failure_detail")),
                }
                if task.get("failure_code") or task.get("failure_detail") else None
            ),
            "domainTaskId": task["id"],
            "subscriptionId": task.get("subscription_id"),
            "season": task.get("season"),
            "episode": task.get("episode"),
        }
        if include_transfer:
            transfer = self._transfer_summary(task)
            if transfer:
                result.update(transfer)
        return result

    def _media_detail(self, task_id: str) -> Dict[str, Any]:
        task = self.pipeline.store.get_task(task_id)
        item = self._media_item(task, include_transfer=True)
        item.update({
            "events": [
                {
                    "id": event["id"],
                    "stage": event["stage"],
                    "fromState": event.get("from_state"),
                    "toState": event.get("to_state"),
                    "detail": _safe(event.get("detail")),
                    "shareUrl": event.get("shareUrl"),
                    "accessCode": event.get("accessCode"),
                    "resourceId": event.get("resourceId"),
                    "shareHash": event.get("shareHash"),
                    "createdAt": event["created_at"],
                }
                for event in self.pipeline.store.events(task_id)
            ],
            "children": [],
            "relatedTasks": [],
        })
        return item

    @staticmethod
    def _event_item(event: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": event["id"],
            "stage": event.get("stage"),
            "fromState": event.get("from_state"),
            "toState": event.get("to_state"),
            "detail": _safe(event.get("detail")),
            "progressCurrent": event.get("progress_current"),
            "progressTotal": event.get("progress_total"),
            "createdAt": event["created_at"],
        }

    @staticmethod
    def _timestamp(value: Optional[str]) -> float:
        if not value:
            return 0
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return 0

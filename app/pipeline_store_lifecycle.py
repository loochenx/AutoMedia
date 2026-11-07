from __future__ import annotations
from dataclasses import dataclass
from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from app.application.pipeline_delivery_context import FrozenDeliveryContext
import json
import sqlite3
import uuid
from contextlib import nullcontext,contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from app.domain import (
    SETTLED_STATE_SQL,
    TRANSITIONS,
    TaskState,
)

from app.pipeline_store_common import (
    RUNNABLE_TASK_STATES,
    SHARED_RETRY_SIBLING_DELAY,
    _RETRY_FROM_SEARCH_CODES,
    utcnow,
    iso,
    parse_iso,
    _task_dict,
)


@dataclass(frozen=True)
class PipelineStoreLifecycleDependencies:
    _add_event_locked: Callable[..., None]


class PipelineStoreLifecycle:
    RUNNABLE_STATES = RUNNABLE_TASK_STATES

    def __init__(
        self,
        conn: sqlite3.Connection,
        dependencies: PipelineStoreLifecycleDependencies,
        delivery_context_factory: Optional[Callable[..., FrozenDeliveryContext]] = None,
        identity_initializer: Callable[[str,FrozenDeliveryContext],FrozenDeliveryContext] | None = None,
    ):
        self.conn = conn
        self.dependencies = dependencies
        self.delivery_context_factory = delivery_context_factory
        self.identity_initializer=identity_initializer

    @contextmanager
    def _create_transaction(self) -> Iterator[None]:
        own=not self.conn.in_transaction
        savepoint='task_create_'+uuid.uuid4().hex
        self.conn.execute('BEGIN IMMEDIATE' if own else f'SAVEPOINT {savepoint}')
        try:
            yield
            if own:self.conn.commit()
            else:self.conn.execute(f'RELEASE SAVEPOINT {savepoint}')
        except BaseException:
            if own:self.conn.rollback()
            else:
                self.conn.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
                self.conn.execute(f'RELEASE SAVEPOINT {savepoint}')
            raise

    def create_task(
        self,
        subscription: Dict[str, Any],
        season: int = 0,
        episode: int = 0,
    ) -> Tuple[Dict[str, Any], bool]:
        task_id = str(uuid.uuid4())
        now = iso()
        tmdb_value = subscription.get("tmdb_id") or subscription.get("tmdbId")
        if tmdb_value is None:
            raise ValueError("订阅缺少 TMDB ID")
        try:
            # Reconciliation must never upgrade an already-created legacy task.
            existing = self.conn.execute(
                """SELECT * FROM pipeline_task WHERE subscription_id=? AND season=? AND episode=?
                   AND state NOT IN ('adopted','cancelled','completed') ORDER BY created_at DESC LIMIT 1""",
                (subscription["id"], int(season), int(episode)),
            ).fetchone()
            if existing is not None:
                return _task_dict(existing), False
            context = (
                self.delivery_context_factory(subscription, int(season), int(episode))
                if self.delivery_context_factory
                else None
            )
            with self._create_transaction():
                existing=self.conn.execute('''SELECT * FROM pipeline_task WHERE subscription_id=? AND season=? AND episode=?
                    AND state NOT IN('adopted','cancelled','completed') ORDER BY created_at DESC LIMIT 1''',
                    (subscription['id'],int(season),int(episode))).fetchone()
                if existing is not None:return _task_dict(existing),False
                self.conn.execute(
                    """INSERT INTO pipeline_task
                       (id, subscription_id, tmdb_id, media_kind, title, season,
                        episode, state, next_run_at, created_at, updated_at,
                        completion_policy,asset_delivery_status,business_stage,frozen_cloud_root,delivery_context_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        task_id,
                        subscription["id"],
                        int(tmdb_value),
                        str(subscription.get("kind") or "tv"),
                        subscription["title"],
                        int(season),
                        int(episode),
                        TaskState.PENDING_SEARCH.value,
                        now,
                        now,
                        now,
                        "asset_delivery_v1",
                        "not_started",
                        "resource_search",
                        context.cloud_root if context else None,
                        context.serialize() if context else None,
                    ),
                )
                if context is not None and self.identity_initializer is not None:
                    context=self.identity_initializer(task_id,context)
                    self.conn.execute('UPDATE pipeline_task SET delivery_context_json=? WHERE id=?',(context.serialize(),task_id))
                self.dependencies._add_event_locked(
                    task_id,
                    subscription["id"],
                    "reconcile",
                    None,
                    TaskState.PENDING_SEARCH.value,
                    "缺失内容已进入处理队列",
                )
            return self.get_task(task_id), True
        except sqlite3.IntegrityError:
            row = self.conn.execute(
                """SELECT * FROM pipeline_task
                   WHERE subscription_id = ? AND season = ? AND episode = ?
                     AND state NOT IN ('adopted', 'cancelled', 'completed')
                   ORDER BY created_at DESC LIMIT 1""",
                (subscription["id"], int(season), int(episode)),
            ).fetchone()
            if row is None:
                raise
            return _task_dict(row), False

    def get_task(self, task_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM pipeline_task WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return _task_dict(row)

    def has_active_lease(self, subscription_id: str) -> bool:
        """Whether this subscription has a pipeline task at an active safe boundary."""
        row = self.conn.execute(
            """SELECT 1 FROM pipeline_task
               WHERE subscription_id = ? AND lease_until IS NOT NULL
                 AND lease_until > ? LIMIT 1""",
            (subscription_id, iso()),
        ).fetchone()
        return row is not None

    def has_unsettled_task(self, subscription_id: str) -> bool:
        """Whether this subscription still has a task that has not landed.

        Failure counts as unsettled on purpose: a failed episode is work that
        did not get done, and a retry -- or the adoption pass, once the local catalog
        reports the file -- will move it.  Only adopted/completed/cancelled
        mean there is nothing left to do here.
        """
        row = self.conn.execute(
            f"""SELECT 1 FROM pipeline_task
               WHERE subscription_id = ? AND state NOT IN {SETTLED_STATE_SQL}
               LIMIT 1""",
            (subscription_id,),
        ).fetchone()
        return row is not None

    def has_unsafe_activity(self, subscription_id: str) -> bool:
        """Return true while any task/transfer cannot safely be discarded.

        A transfer confirmation task intentionally releases its lease between
        polls.  Lease presence alone therefore cannot protect a restart from
        deleting an in-flight 115 operation.
        """
        row = self.conn.execute(
            """SELECT 1 FROM pipeline_task
               WHERE subscription_id = ?
                 AND state IN (
                   'searching', 'pending_transfer', 'transferring',
                   'pending_organize', 'organizing', 'pending_strm',
                   'generating_strm', 'pending_delivery', 'awaiting_delivery'
                 ) LIMIT 1""",
            (subscription_id,),
        ).fetchone()
        if row is not None:
            return True
        row = self.conn.execute(
            """SELECT 1 FROM transfer_job transfer
               JOIN transfer_job_task link ON link.transfer_job_id = transfer.id
               JOIN pipeline_task task ON task.id = link.task_id
               WHERE task.subscription_id = ?
                 AND transfer.state NOT IN ('completed', 'failed', 'cancelled')
               LIMIT 1""",
            (subscription_id,),
        ).fetchone()
        return row is not None

    def clear_subscription_history(self, subscription_id: str) -> Dict[str, Any]:
        """Remove only this subscription's derived pipeline history.

        Media snapshots, collected resources, 115 credentials, STRM files and
        cloud content deliberately remain outside this reset boundary.
        """
        task_ids = [
            row["id"]
            for row in self.conn.execute(
                "SELECT id FROM pipeline_task WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchall()
        ]
        protected_where = """(
               completion_policy='asset_delivery_v1' OR delivery_intent_id IS NOT NULL
               OR delivery_receipt_id IS NOT NULL OR delivery_reservation_id IS NOT NULL)"""
        protected = [
            dict(row)
            for row in self.conn.execute(
                f"SELECT id,state FROM pipeline_task WHERE subscription_id=? AND {protected_where}",
                (subscription_id,),
            )
        ]
        if any(row["state"] not in {"completed", "adopted", "cancelled"} for row in protected):
            raise ValueError("新交付策略仍有未结算任务，请先完成核对或安全取消，再清理历史")
        retained_ids = {row["id"] for row in protected}
        removable_ids = [task_id for task_id in task_ids if task_id not in retained_ids]
        transfer_ids = [
            row["transfer_id"]
            for row in self.conn.execute(
                """SELECT DISTINCT transfer_id FROM (
                       SELECT transfer_job_id AS transfer_id FROM pipeline_task
                        WHERE subscription_id = ? AND transfer_job_id IS NOT NULL
                       UNION ALL
                       SELECT link.transfer_job_id AS transfer_id
                         FROM transfer_job_task link
                         JOIN pipeline_task task ON task.id = link.task_id
                        WHERE task.subscription_id = ?
                   ) WHERE transfer_id IS NOT NULL""",
                (subscription_id, subscription_id),
            ).fetchall()
        ]
        counts: Dict[str, Any] = {
            "tasks": len(removable_ids),
            "retainedTasks": len(retained_ids),
            "events": int(
                self.conn.execute(
                    f"""SELECT COUNT(*) FROM pipeline_event WHERE subscription_id=? AND
                    (task_id IS NULL OR task_id NOT IN (
                        SELECT id FROM pipeline_task WHERE subscription_id=? AND {protected_where}))""",
                    (subscription_id, subscription_id),
                ).fetchone()[0]
            ),
            "candidates": int(
                self.conn.execute(
                    f"""SELECT COUNT(*) FROM resource_candidate candidate
                   JOIN pipeline_task task ON task.id = candidate.task_id
                   WHERE task.subscription_id = ? AND NOT {protected_where}""",
                    (subscription_id,),
                ).fetchone()[0]
            ),
            # Kept internal to the reset coordinator.  It is never exposed by
            # an API response or stored in a job event.
            "taskIds": removable_ids,
        }
        with self.conn:
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = NULL WHERE id = ?",
                (subscription_id,),
            )
            self.conn.execute("DELETE FROM task_log WHERE sub_id = ?", (subscription_id,))
            for task_id in removable_ids:
                self.conn.execute("DELETE FROM pipeline_event WHERE task_id=?", (task_id,))
            self.conn.execute(
                "DELETE FROM pipeline_event WHERE subscription_id=? AND task_id IS NULL",
                (subscription_id,),
            )
            self.conn.execute(
                "DELETE FROM subscription_resource_refresh WHERE subscription_id = ?",
                (subscription_id,),
            )
            for task_id in removable_ids:
                self.conn.execute("DELETE FROM pipeline_task WHERE id=?", (task_id,))
            for task_id in retained_ids:
                self.conn.execute(
                    "UPDATE pipeline_task SET history_hidden_at=? WHERE id=?", (iso(), task_id)
                )
            for transfer_id in transfer_ids:
                self.conn.execute(
                    """DELETE FROM transfer_job
                         WHERE id = ?
                           AND NOT EXISTS (
                             SELECT 1 FROM transfer_job_task WHERE transfer_job_id = ?
                           )
                           AND NOT EXISTS (
                             SELECT 1 FROM pipeline_task WHERE transfer_job_id = ?
                           )""",
                    (transfer_id, transfer_id, transfer_id),
                )
        return counts

    def list_tasks(
        self,
        state: Optional[str] = None,
        subscription_id: Optional[str] = None,
        limit: int = 200,
        failure_stage: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["history_hidden_at IS NULL"]
        params: List[Any] = []
        if state:
            clauses.append("state = ?")
            params.append(state)
        if subscription_id:
            clauses.append("subscription_id = ?")
            params.append(subscription_id)
        if failure_stage:
            clauses.append("failure_stage = ?")
            params.append(failure_stage)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        rows = self.conn.execute(
            f"SELECT * FROM pipeline_task{where} ORDER BY updated_at DESC LIMIT ?", params
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def tasks_for_media(self, tmdb_id: int, *, related_tmdb_ids: tuple[int,...] = ()) -> List[Dict[str, Any]]:
        if related_tmdb_ids:
            rows = self.conn.execute('''SELECT * FROM pipeline_task WHERE tmdb_id IN (SELECT value FROM json_each(?))
                AND media_kind='tv' AND history_hidden_at IS NULL ORDER BY updated_at DESC''',
                (json.dumps([int(tmdb_id),*related_tmdb_ids]),))
        else:
            rows = self.conn.execute('''SELECT * FROM pipeline_task WHERE tmdb_id=? AND history_hidden_at IS NULL
                ORDER BY updated_at DESC''', (int(tmdb_id),))
        return [_task_dict(row) for row in rows]

    def counts(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS count FROM pipeline_task WHERE history_hidden_at IS NULL GROUP BY state"
        ).fetchall()
        return {row["state"]: int(row["count"]) for row in rows}

    def import_trend(self, days: int = 7) -> Dict[str, int]:
        """近两个等长窗口各入库了多少集。

        一个孤零零的「本周 14」读不出什么；上一个同样长的窗口摆在旁边，
        才知道是在往前走还是卡住了。
        """
        now = utcnow()
        recent = iso(now - timedelta(days=days))
        earlier = iso(now - timedelta(days=days * 2))
        row = self.conn.execute(
            """SELECT SUM(completed_at >= ?) AS recent,
                      SUM(completed_at >= ? AND completed_at < ?) AS previous
                 FROM pipeline_task
                WHERE state = 'completed' AND completed_at IS NOT NULL""",
            (recent, earlier, recent),
        ).fetchone()
        return {
            "recent": int(row["recent"] or 0),
            "previous": int(row["previous"] or 0),
        }

    def set_fields(self, task_id: str, **fields: Any) -> Dict[str, Any]:
        if not fields:
            return self.get_task(task_id)
        fields["updated_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE pipeline_task SET {columns} WHERE id = ?",
                (*fields.values(), task_id),
            )
        return self.get_task(task_id)

    def acquire_next(self, lease_seconds: int = 60) -> Optional[Dict[str, Any]]:
        now = iso()
        states = ",".join("?" for _ in self.RUNNABLE_STATES)
        row = self.conn.execute(
            f"""SELECT * FROM pipeline_task
                WHERE state IN ({states})
                  AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
                  AND completion_policy = 'asset_delivery_v1'
                  AND (state != 'pending_search' OR EXISTS (
                    SELECT 1 FROM subscription sub
                    WHERE sub.id = pipeline_task.subscription_id AND sub.enabled = 1
                  ))
                  AND (next_run_at IS NULL OR next_run_at <= ?)
                  AND (lease_until IS NULL OR lease_until <= ?)
                ORDER BY CASE state
                    WHEN 'pending_delivery' THEN 1
                    WHEN 'pending_strm' THEN 2
                    WHEN 'pending_organize' THEN 3
                    WHEN 'transferring' THEN 4
                    WHEN 'pending_transfer' THEN 5
                    WHEN 'pending_search' THEN 6
                    WHEN 'awaiting_delivery' THEN 7
                    ELSE 10 END,
                    created_at ASC LIMIT 1""",
            (*self.RUNNABLE_STATES, now, now),
        ).fetchone()
        if row is None:
            return None
        lease_until = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            updated = self.conn.execute(
                """UPDATE pipeline_task SET lease_until = ?, updated_at = ?
                   WHERE id = ? AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
                     AND state = ?
                     AND (lease_until IS NULL OR lease_until <= ?)""",
                (lease_until, now, row["id"], row["state"], now),
            )
        if updated.rowcount != 1:
            return None
        return self.get_task(row["id"])

    def pending_organize_siblings(
        self, task_id: str, cloud_drive_id: str, limit: int
    ) -> List[Dict[str, Any]]:
        """还在等整理、和这条任务用同一个云盘的其它任务。

        整理阶段会把同一个目标目录的一批任务合并成一次搬运。目标目录要靠命名
        规则算出来，SQL 里表达不了，所以这里只做能索引的那部分筛选，剩下的交
        给调用方逐条比对——因此多取一些候选，别让筛掉的那几条占了名额。
        """
        now = iso()
        rows = self.conn.execute(
            """SELECT * FROM pipeline_task
               WHERE state = 'pending_organize'
                 AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
                 AND cloud_drive_id = ?
                 AND id != ?
                 AND (next_run_at IS NULL OR next_run_at <= ?)
                 AND (lease_until IS NULL OR lease_until <= ?)
               ORDER BY created_at ASC LIMIT ?""",
            (cloud_drive_id, task_id, now, now, max(int(limit), 0)),
        ).fetchall()
        return [dict(row) for row in rows]

    def claim_lease(self, task_id: str, lease_seconds: int) -> bool:
        """租下一条没人拿着的任务。拿到返回 True，被别人抢先了返回 False。"""
        now = iso()
        lease_until = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            updated = self.conn.execute(
                """UPDATE pipeline_task SET lease_until = ?, updated_at = ?
                   WHERE id = ? AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
                     AND (lease_until IS NULL OR lease_until <= ?)""",
                (lease_until, now, task_id, now),
            )
        return updated.rowcount == 1

    def release(self, task_id: str, next_run_at: Optional[datetime] = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE pipeline_task SET lease_until = NULL, next_run_at = ?, updated_at = ? WHERE id = ?",
                (iso(next_run_at) if next_run_at else None, iso(), task_id),
            )

    def recover_expired_leases(self) -> int:
        """Recover every task abandoned by the previous worker process.

        This runs once at service startup, so even a lease whose timestamp is
        still in the future belongs to the dead worker and must be cleared.
        Non-runnable intermediate states are rolled back to their idempotent
        stage boundary before the queue starts.
        """
        now = iso()
        recovered: Set[str] = set()
        interrupted = {
            TaskState.SEARCHING.value: TaskState.PENDING_SEARCH.value,
            TaskState.ORGANIZING.value: TaskState.PENDING_ORGANIZE.value,
            TaskState.GENERATING_STRM.value: TaskState.PENDING_STRM.value,
        }
        with self.conn:
            rows = self.conn.execute(
                """SELECT * FROM pipeline_task
                   WHERE state IN ('searching', 'organizing', 'generating_strm')
                     AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL"""
            ).fetchall()
            for row in rows:
                target = interrupted[row["state"]]
                self.conn.execute(
                    """UPDATE pipeline_task SET state = ?, lease_until = NULL,
                       next_run_at = ?, updated_at = ? WHERE id = ?""",
                    (target, now, now, row["id"]),
                )
                self.dependencies._add_event_locked(
                    row["id"],
                    row["subscription_id"],
                    "recovery",
                    row["state"],
                    target,
                    "服务重启后已回到可安全重试的阶段",
                )
                recovered.add(row["id"])

            runnable = ",".join("?" for _ in self.RUNNABLE_STATES)
            leased = self.conn.execute(
                f"""SELECT id FROM pipeline_task WHERE lease_until IS NOT NULL
                    AND state IN ({runnable}) AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL""",
                self.RUNNABLE_STATES,
            ).fetchall()
            recovered.update(row["id"] for row in leased)
            self.conn.execute(
                f"""UPDATE pipeline_task SET lease_until = NULL, next_run_at = ?, updated_at = ?
                    WHERE lease_until IS NOT NULL AND state IN ({runnable})
                      AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL""",
                (now, now, *self.RUNNABLE_STATES),
            )
        return len(recovered)

    def transition(
        self,
        task_id: str,
        target: TaskState,
        stage: str,
        detail: str,
        fields: Optional[Dict[str, Any]] = None,
        next_run_at: Optional[datetime] = None,
        quiet: bool = False,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """``quiet`` 只改状态，不往时间线里写一行。

        留给「原地打转」的那几步：状态确实动了，但对着时间线的人来说什么都
        没发生，把它记下来只是把真正的线索埋进重复里。
        """

        task = self.get_task(task_id)
        if task.get("delivery_hold_reason"):
            raise ValueError("交付任务已暂停，请先核对冻结配置后恢复")
        current = TaskState(task["state"])
        if target != current and target not in TRANSITIONS.get(current, set()):
            raise ValueError(f"invalid task transition: {current.value} -> {target.value}")
        values = dict(fields or {})
        values.update(
            {
                "state": target.value,
                "updated_at": iso(),
                "lease_until": None,
                "next_run_at": iso(next_run_at) if next_run_at else None,
            }
        )
        if target in {TaskState.COMPLETED, TaskState.ADOPTED} and target != current:
            # Both mean the episode is in the library; the timestamp is what
            # the clear watermark and the media history sort on.  Only the
            # move into the state sets it: a settled task that stays settled
            # while some field is corrected -- the file it points at was
            # replaced, say -- entered the library when it entered it, and
            # restamping that would send an old episode to the top of the
            # history for a reason the history cannot show.
            values["completed_at"] = iso()
        if target != TaskState.FAILED:
            # 失败信息说的是「现在卡在哪」，不是履历。任务一旦离开 failed，这
            # 几列就得跟着清掉：否则一集明明已经入库，卡片上还挂着当初转存被
            # 拒的那句话，状态和说明互相打架；`retryable` 也一样，留着就是一个
            # 按下去只会报错的「重试」。
            values.setdefault("failure_stage", None)
            values.setdefault("failure_code", None)
            values.setdefault("failure_detail", None)
            values.setdefault("retryable", 0)
        columns = ", ".join(f"{key} = ?" for key in values)
        with self.conn if commit else nullcontext():
            self.conn.execute(
                f"UPDATE pipeline_task SET {columns} WHERE id = ?",
                (*values.values(), task_id),
            )
            if not quiet:
                self.dependencies._add_event_locked(
                    task_id,
                    task["subscription_id"],
                    stage,
                    current.value,
                    target.value,
                    detail,
                    "error" if target == TaskState.FAILED else "info",
                )
        return self.get_task(task_id)

    def adopt_local_asset(self, proof: dict) -> bool:
        """Adopt only untouched tasks; receipt and status share one transaction."""
        if self.conn.in_transaction:
            raise RuntimeError("local_adoption_requires_idle_connection")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            task = self.get_task(proof["task_id"])
            try:
                envelope = json.loads(task.get('delivery_context_json') or '{}')
            except (TypeError, ValueError):
                return False
            if not isinstance(envelope, dict):
                return False
            if task["state"] not in {
                "pending_search",
                "waiting_resource",
                "awaiting_selection",
            } or any(
                task.get(key)
                for key in (
                    "transfer_job_id",
                    "delivery_reservation_id",
                    "delivery_intent_id",
                    "delivery_receipt_id",
                    "delivery_hold_reason",
                    "drivemby_gate_json",
                )
            ):
                return False
            episode_id = None
            if envelope.get('schema') == 2:
                from app.application.pipeline_delivery_context import FrozenDeliveryContextV2
                from app.services.episode_identity.inventory_reuse import check_reuse_policy, validate_reuse

                context = FrozenDeliveryContextV2(**envelope)
                lease = parse_iso(task.get('lease_until'))
                if (lease is not None and lease > utcnow() or any(task.get(key) for key in (
                    'episode_hold_reason','organizer_intent_json','organizer_proof_json','cloud_file_id','transferred_cloud_file_id',
                )) or not check_reuse_policy(self.conn,task,context)):
                    return False
                validate_reuse(self.conn,task,context,proof)
                episode_id = context.episode_identity_id
            elif not self.conn.execute(
                """SELECT 1 FROM media_asset a
                JOIN asset_version v ON v.id=a.current_version_id
                JOIN asset_root r ON r.id=a.root_id
                WHERE a.id=:asset_id AND a.current_version_id=:asset_version_id AND a.state='present'
                AND a.root_id=:root_id AND a.path=:path AND a.last_seen_scan_id=:scan_id
                AND r.published_scan_id=:scan_id AND r.health='healthy'
                AND r.binding_version=:binding_version AND r.change_seq=:change_seq
                AND json_extract(v.observation_json,'$.sha256')=:sha256
                AND json_extract(v.observation_json,'$.identity.tmdb_id')=:tmdb
                AND json_extract(v.observation_json,'$.identity.kind')=:kind
                AND COALESCE(json_extract(v.observation_json,'$.identity.season'),0)=:season
                AND COALESCE(json_extract(v.observation_json,'$.identity.episode'),0)=:episode""",
                {
                    **proof,
                    "tmdb": task["tmdb_id"],
                    "kind": task["media_kind"],
                    "season": task["season"],
                    "episode": task["episode"],
                },
            ).fetchone():
                raise ValueError("本地资产证据已变化，请重新扫描")
            self.conn.execute(
                """INSERT INTO local_adoption_receipt VALUES
                (:task_id,:root_id,:scan_id,:asset_id,:asset_version_id,:path,:sha256,
                 :binding_version,:change_seq,:verified_at)""",
                {**proof, "verified_at": iso()},
            )
            if episode_id is not None:
                self.conn.execute('INSERT INTO episode_inventory_reuse VALUES(?,?,?,?)',
                                  (task['id'],episode_id,proof['asset_version_id'],proof['binding_version']))
            self.conn.execute(
                """UPDATE pipeline_task SET state='adopted',completed_at=?,updated_at=?,
                lease_until=NULL,next_run_at=NULL,retryable=0 WHERE id=?""",
                (iso(), iso(), task["id"]),
            )
            self.dependencies._add_event_locked(
                task["id"],
                task["subscription_id"],
                "reconcile",
                task["state"],
                "adopted",
                "已核验本地资产并收编；没有执行本次转存或交付",
            )
        return True

    def fail(
        self,
        task_id: str,
        stage: str,
        code: str,
        detail: str,
        retryable: bool,
        resume_state: TaskState,
    ) -> Dict[str, Any]:
        # ``retry`` 就是拿这一列去 ``transition``，所以从「失败」到不了的地方，
        # 这里写进去也没用——只会把 ``ValueError`` 推迟到人点重试的那一刻，
        # 落在一个恢复不了的任务上。当场拦住，让写的人立刻知道。
        if resume_state not in TRANSITIONS[TaskState.FAILED]:
            raise ValueError(
                f"failed 恢复不到 {resume_state.value}，"
                f"能去的是 {sorted(item.value for item in TRANSITIONS[TaskState.FAILED])}"
            )
        return self.transition(
            task_id,
            TaskState.FAILED,
            stage,
            detail,
            {
                "failure_stage": stage,
                "failure_code": code,
                "failure_detail": detail,
                "retryable": 1 if retryable else 0,
                "resume_state": resume_state.value,
            },
        )

    def hold_delivery_task(self, task_id: str, reason: str) -> Dict[str, Any]:
        """Stop acquisition without erasing the precise stage or its receipts."""
        now = iso()
        with self.conn:
            row = self.conn.execute(
                """UPDATE pipeline_task SET delivery_hold_reason=?, delivery_held_at=?,
                   lease_until=NULL, updated_at=?
                   WHERE id=? AND completion_policy NOT IN ('legacy_emby','legacy_dual')
                     AND state NOT IN ('completed','adopted','cancelled')
                     AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL RETURNING *""",
                (reason, now, now, task_id),
            ).fetchone()
            if row is not None:
                self.dependencies._add_event_locked(
                    task_id,
                    row["subscription_id"],
                    "asset_delivery",
                    row["state"],
                    row["state"],
                    f"交付已暂停：{reason}",
                )
        return self.get_task(task_id)

    def release_delivery_hold(self, task_id: str, reason: str) -> Dict[str, Any]:
        """Called only after the runtime validates the frozen boundary again."""
        now = iso()
        task = self.get_task(task_id)
        target = {
            "searching": "pending_search",
            "organizing": "pending_organize",
            "generating_strm": "pending_strm",
        }.get(task["state"], task["state"])
        with self.conn:
            row = self.conn.execute(
                """UPDATE pipeline_task SET delivery_hold_reason=NULL, delivery_held_at=NULL,
                   state=?, lease_until=NULL, next_run_at=?, updated_at=?
                   WHERE id=? AND delivery_hold_reason=? AND state=? RETURNING *""",
                (target, now, now, task_id, reason, task["state"]),
            ).fetchone()
            if row is None:
                raise ValueError("交付暂停状态已变化，请刷新后重试")
            self.dependencies._add_event_locked(
                task_id,
                row["subscription_id"],
                "asset_delivery",
                task["state"],
                row["state"],
                "冻结配置已核对，已恢复原交付阶段",
            )
        return self.get_task(task_id)

    def retry(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task.get("episode_hold_reason"):
            raise ValueError("尚未到播出日期或日期未知，请先核对排期")
        if task.get("delivery_hold_reason"):
            raise ValueError("交付任务已暂停，请先核对冻结配置后恢复")
        if task["state"] != TaskState.FAILED.value or not task["retryable"]:
            raise ValueError("task is not retryable")
        if (
            task.get("delivery_reservation_id")
            and task.get("failure_stage") == "transfer"
        ):
            from app.application.delivery_reservation import (
                DeliveryReservationError,
                DeliveryReservationService,
            )

            if DeliveryReservationService.can_rotate_failure_code(
                task.get("failure_code"),
            ):
                try:
                    DeliveryReservationService(
                        self.conn,
                    ).prepare_confirmed_no_effect_retry(task_id)
                except DeliveryReservationError as exc:
                    raise ValueError(
                        "原转存结果仍需人工核对，不能再次提交 115"
                    ) from exc
            elif DeliveryReservationService.requires_manual_reconciliation(task):
                raise ValueError("原转存结果仍需人工核对，不能再次提交 115")
        # A season-pack transfer is one provider operation shared by several
        # episode tasks.  Retry the group once instead of letting every failed
        # episode submit the same 115 share independently.
        transfer_id = task.get("transfer_job_id")
        if transfer_id and task.get("failure_stage") == "transfer":
            linked = self.conn.execute(
                """SELECT task.* FROM pipeline_task task
                   JOIN transfer_job_task link ON link.task_id = task.id
                   WHERE link.transfer_job_id = ?
                   ORDER BY task.season, task.episode""",
                (transfer_id,),
            ).fetchall()
            retryable_group = [
                row
                for row in linked
                if row["state"] == TaskState.FAILED.value
                and bool(row["retryable"])
                and row["failure_stage"] == "transfer"
                and not row["delivery_hold_reason"]
            ]
            # 「115 拒绝转存这个分享」这条失败本来就把任务送回了换源，手动重试
            # 要接着这个意思走：回到搜索，先试别的来源。带上 retry_transfer_id
            # 是为了让这一次别去读那条还新鲜的拒绝记录——那是给同批任务省请求
            # 用的，不该把用户亲手点的这一次也一起挡掉。
            #
            # 「转存回来一个文件也对不上」是同一类：那份包已经完整收在手里了，
            # 再收一次收到的还是同样几个文件，对不上的仍旧对不上。要么换个源，
            # 要么由人指认包里的哪个文件就是这一集（confirm-file）——重转不是出路。
            refused = task.get("failure_code") in _RETRY_FROM_SEARCH_CODES
            resume = TaskState.PENDING_SEARCH if refused else TaskState.PENDING_TRANSFER
            # A rejected/uncertain receive has no provider task to resume.
            # Retrying it must create one replacement transfer; otherwise the
            # failed row is reused and the retry can never submit again.
            if task.get("failure_code") in {
                "share_receive_rejected",
                "share_unavailable_uncertain",
                "provider_unconfirmed",
                "duplicate_unresolved",
            }:
                # Keep the failed row until the worker performs its bounded
                # read-only reconciliation.  If the provider still has an
                # active receive task it can be resumed; otherwise the worker
                # supersedes this row and creates one replacement transfer.
                pass
            if len(retryable_group) > 1:
                reservation_service = None
                if (
                    task.get("delivery_reservation_id")
                    and DeliveryReservationService.can_rotate_failure_code(
                        task.get("failure_code"),
                    )
                ):
                    from app.application.delivery_reservation import DeliveryReservationService

                    reservation_service = DeliveryReservationService(self.conn)
                    for row in retryable_group:
                        if row["id"] != task_id and row["delivery_reservation_id"]:
                            reservation_service.prepare_confirmed_no_effect_retry(row["id"])
                started = utcnow()
                now = iso(started)
                # 整组回到「待转存」，只有被点的那一集带着 retry_transfer_id ——
                # 它是唯一去核验旧转存、并向 115 提交那一次请求的人。其余各集晚
                # 一步醒来，`find_or_create_transfer` 会把它们挂到同一条转存上，
                # 115 仍然只被请求一次。
                #
                # 从前其余各集被放去 waiting_resource，本意是「等资源回来再说」，
                # 但人工粘进来的链接根本不在资源库里：`attach_transfer_for_covered_tasks`
                # 一看候选没有 resource_id 就直接返回空，谁也不会再来接它们。于是
                # 一次同链接补的十集，重试之后只有被点的那一集能走完。
                later = iso(started + SHARED_RETRY_SIBLING_DELAY)
                with self.conn:
                    for row in retryable_group:
                        leader = row["id"] == task_id
                        self.conn.execute(
                            """UPDATE pipeline_task SET state = ?, failure_stage = NULL,
                               failure_code = NULL, failure_detail = NULL,
                               retryable = 0, next_run_at = ?, lease_until = NULL,
                               retry_transfer_id = ?, attempt_count = ?, updated_at = ? WHERE id = ?""",
                            (
                                resume.value,
                                now if leader else later,
                                transfer_id if leader else None,
                                int(row["attempt_count"] or 0) + 1,
                                now,
                                row["id"],
                            ),
                        )
                        self.dependencies._add_event_locked(
                            row["id"],
                            row["subscription_id"],
                            "retry",
                            TaskState.FAILED.value,
                            resume.value,
                            (
                                "共享转存组已重置，本集重新选源并再问一次115"
                                if refused
                                else "共享转存组已重置，本集重新提交一次115转存"
                            )
                            if leader
                            else (
                                "共享转存组已重置，本集稍后跟着重新选源"
                                if refused
                                else "共享转存组已重置，本集等同一次115转存的结果"
                            ),
                        )
                return self.get_task(task_id)
            if refused or task.get("failure_code") in {
                "share_receive_rejected",
                "share_unavailable_uncertain",
                "provider_unconfirmed",
                "duplicate_unresolved",
            }:
                return self.transition(
                    task_id,
                    resume,
                    "retry",
                    "已安排一次重试，先换源；仍是这个分享就再问一次115"
                    if refused
                    else "已安排一次受控转存重试，先核验原转存结果",
                    {"retry_transfer_id": transfer_id},
                    utcnow(),
                )
        target = TaskState(task.get("resume_state") or TaskState.PENDING_SEARCH.value)
        return self.transition(
            task_id,
            target,
            "retry",
            "用户手动从失败阶段继续执行",
            {
                "failure_stage": None,
                "failure_code": None,
                "failure_detail": None,
                "retryable": 0,
                "retry_transfer_id": None,
                "attempt_count": int(task.get("attempt_count") or 0) + 1,
            },
            utcnow(),
        )

    def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task.get("delivery_hold_reason"):
            raise ValueError("交付任务已暂停，请先核对冻结配置后恢复")
        if task.get("completion_policy") == "asset_delivery_v1" and task.get(
            "delivery_reservation_id"
        ):
            from app.application.delivery_reservation import DeliveryReservationService

            DeliveryReservationService(self.conn).cancel_task_claim(task_id)
            return self.get_task(task_id)
        allowed = {
            TaskState.PENDING_SEARCH.value,
            TaskState.WAITING_RESOURCE.value,
            TaskState.AWAITING_SELECTION.value,
            TaskState.PENDING_TRANSFER.value,
            TaskState.FAILED.value,
        }
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            task = self.get_task(task_id)
            if task.get("lease_until") and task["lease_until"] > iso():
                raise ValueError("任务正在处理，请稍后取消")
            if task["state"] not in allowed or task.get("delivery_reservation_id"):
                raise ValueError("当前阶段不能安全取消")
            return self.transition(
                task_id,
                TaskState.CANCELLED,
                "cancel",
                "用户取消了尚未执行的任务",
                commit=False,
            )

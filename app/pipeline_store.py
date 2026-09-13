import base64
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.domain import (
    CandidateMatcher,
    FINISHED_STATE_SQL, SERIES_ENDED_SQL, SETTLED_STATE_SQL, STATE_LABELS,
    TRANSITIONS, TaskState, advancing_events,
    resource_access_code, resource_share_hash, canonical_share_url,
    resource_url_hash, resource_url_with_access, transfer_label,
    transfer_type_for_url,
)

# A transfer_job in one of these states will never be polled again, so its
# receive phase has to be terminal too.
TERMINAL_TRANSFER_STATES = frozenset({"completed", "failed"})

# 一组共享同一次转存的任务被重试时，只有领头的那一集立刻可跑。其余各集推迟这
# 么久再醒来，好让领头的先把旧转存作废、建出替换的那一条——worker 是串行的，
# 抢在前面只会撞上还没被取代的失败记录。
SHARED_RETRY_SIBLING_DELAY = timedelta(seconds=120)
# 「115 拒绝转存这个分享」这句结论能替同批任务挡多久。短了省不下几次写操作，
# 长了就把一个后来又能收的分享一直摁在失败上。
SHARED_NOT_RECEIVABLE_WINDOW = timedelta(hours=6)
# 重试这两类失败时，要回到「换个源」而不是「把同一份包再收一次」：115 拒收过的
# 分享再问一遍多半还是拒收；已经完整收在手里、一个文件也对不上的包，再收一次收到
# 的还是同样几个文件。
_RETRY_FROM_SEARCH_CODES = {"share_not_receivable", "file_not_matched"}


class TransferAlreadySubmittedError(RuntimeError):
    """A receive request for this share is already in flight on this drive."""



def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: Optional[datetime] = None) -> str:
    return (value or utcnow()).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _task_dict(row: sqlite3.Row) -> Dict[str, Any]:
    result = dict(row)
    result["stateLabel"] = STATE_LABELS.get(TaskState(result["state"]), result["state"])
    result["retryable"] = bool(result.get("retryable"))
    return result


class PipelineStore:
    RUNNABLE_STATES = (
        TaskState.PENDING_SEARCH.value,
        TaskState.PENDING_TRANSFER.value,
        TaskState.TRANSFERRING.value,
        TaskState.PENDING_ORGANIZE.value,
        TaskState.PENDING_STRM.value,
        TaskState.PENDING_EMBY.value,
        TaskState.AWAITING_EMBY.value,
    )

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._catalog: Optional[Any] = None

    @property
    def catalog(self) -> Any:
        # Built lazily and kept: the constructor loads OpenCC dictionaries, so
        # rebuilding it on every candidate read would be wasteful.
        if self._catalog is None:
            from app.resource_catalog import ResourceCatalog

            self._catalog = ResourceCatalog(self.conn)
        return self._catalog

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
            with self.conn:
                self.conn.execute(
                    """INSERT INTO pipeline_task
                       (id, subscription_id, tmdb_id, media_kind, title, season,
                        episode, state, next_run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                    ),
                )
                self._add_event_locked(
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
        did not get done, and a retry -- or the adoption pass, once Emby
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
                   'generating_strm', 'pending_emby', 'awaiting_emby'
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
            row["id"] for row in self.conn.execute(
                "SELECT id FROM pipeline_task WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchall()
        ]
        transfer_ids = [
            row["transfer_id"] for row in self.conn.execute(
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
            "tasks": len(task_ids),
            "events": int(self.conn.execute(
                "SELECT COUNT(*) FROM pipeline_event WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchone()[0]),
            "candidates": int(self.conn.execute(
                """SELECT COUNT(*) FROM resource_candidate candidate
                   JOIN pipeline_task task ON task.id = candidate.task_id
                   WHERE task.subscription_id = ?""",
                (subscription_id,),
            ).fetchone()[0]),
            # Kept internal to the reset coordinator.  It is never exposed by
            # an API response or stored in a job event.
            "taskIds": task_ids,
        }
        with self.conn:
            self.conn.execute(
                "UPDATE subscription SET last_reconciled_at = NULL WHERE id = ?",
                (subscription_id,),
            )
            self.conn.execute(
                "DELETE FROM task_log WHERE sub_id = ?", (subscription_id,)
            )
            self.conn.execute(
                "DELETE FROM pipeline_event WHERE subscription_id = ?",
                (subscription_id,),
            )
            self.conn.execute(
                "DELETE FROM subscription_resource_refresh WHERE subscription_id = ?",
                (subscription_id,),
            )
            self.conn.execute(
                "DELETE FROM pipeline_task WHERE subscription_id = ?",
                (subscription_id,),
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
        clauses = []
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

    def tasks_for_media(self, tmdb_id: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM pipeline_task WHERE tmdb_id = ?
               ORDER BY updated_at DESC""",
            (int(tmdb_id),),
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def counts(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS count FROM pipeline_task GROUP BY state"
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
                  AND (state != 'pending_search' OR EXISTS (
                    SELECT 1 FROM subscription sub
                    WHERE sub.id = pipeline_task.subscription_id AND sub.enabled = 1
                  ))
                  AND (next_run_at IS NULL OR next_run_at <= ?)
                  AND (lease_until IS NULL OR lease_until <= ?)
                ORDER BY CASE state
                    WHEN 'pending_emby' THEN 1
                    WHEN 'pending_strm' THEN 2
                    WHEN 'pending_organize' THEN 3
                    WHEN 'transferring' THEN 4
                    WHEN 'pending_transfer' THEN 5
                    WHEN 'pending_search' THEN 6
                    WHEN 'awaiting_emby' THEN 7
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
                   WHERE id = ? AND (lease_until IS NULL OR lease_until <= ?)""",
                (lease_until, now, row["id"], now),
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
                   WHERE id = ? AND (lease_until IS NULL OR lease_until <= ?)""",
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
                "SELECT * FROM pipeline_task WHERE state IN ('searching', 'organizing', 'generating_strm')"
            ).fetchall()
            for row in rows:
                target = interrupted[row["state"]]
                self.conn.execute(
                    """UPDATE pipeline_task SET state = ?, lease_until = NULL,
                       next_run_at = ?, updated_at = ? WHERE id = ?""",
                    (target, now, now, row["id"]),
                )
                self._add_event_locked(
                    row["id"], row["subscription_id"], "recovery", row["state"], target,
                    "服务重启后已回到可安全重试的阶段",
                )
                recovered.add(row["id"])

            runnable = ",".join("?" for _ in self.RUNNABLE_STATES)
            leased = self.conn.execute(
                f"""SELECT id FROM pipeline_task WHERE lease_until IS NOT NULL
                    AND state IN ({runnable})""",
                self.RUNNABLE_STATES,
            ).fetchall()
            recovered.update(row["id"] for row in leased)
            self.conn.execute(
                f"""UPDATE pipeline_task SET lease_until = NULL, next_run_at = ?, updated_at = ?
                    WHERE lease_until IS NOT NULL AND state IN ({runnable})""",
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
    ) -> Dict[str, Any]:
        """``quiet`` 只改状态，不往时间线里写一行。

        留给「原地打转」的那几步：状态确实动了，但对着时间线的人来说什么都
        没发生，把它记下来只是把真正的线索埋进重复里。
        """

        task = self.get_task(task_id)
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
        with self.conn:
            self.conn.execute(
                f"UPDATE pipeline_task SET {columns} WHERE id = ?",
                (*values.values(), task_id),
            )
            if not quiet:
                self._add_event_locked(
                    task_id,
                    task["subscription_id"],
                    stage,
                    current.value,
                    target.value,
                    detail,
                    "error" if target == TaskState.FAILED else "info",
                )
        return self.get_task(task_id)

    def adopt_present_episodes(
        self, subscription_id: str, present: Set[Tuple[int, int]]
    ) -> int:
        """Settle open tasks whose episode is already in the library.

        Reconciliation is otherwise purely additive: it creates a task for
        every aired episode nobody has, and touches nothing else.  An episode
        that arrived by another route -- a season pack covering the whole
        show, a manual transfer -- therefore kept its old task forever,
        queued against content that was already on disk.  ``failed`` rows are
        adopted too: a failure whose episode has since turned up is not a
        failure anyone can still act on.
        """
        if not present:
            return 0
        rows = self.conn.execute(
            f"""SELECT id, season, episode FROM pipeline_task
                WHERE subscription_id = ?
                  AND state NOT IN {SETTLED_STATE_SQL}""",
            (subscription_id,),
        ).fetchall()
        adopted = 0
        for row in rows:
            if (int(row["season"]), int(row["episode"])) not in present:
                continue
            self.transition(
                row["id"],
                TaskState.ADOPTED,
                "reconcile",
                "该集已在 Emby 中，任务归档",
            )
            adopted += 1
        return adopted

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

    def retry(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["state"] != TaskState.FAILED.value or not task["retryable"]:
            raise ValueError("task is not retryable")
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
                row for row in linked
                if row["state"] == TaskState.FAILED.value
                and bool(row["retryable"])
                and row["failure_stage"] == "transfer"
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
            resume = (
                TaskState.PENDING_SEARCH if refused else TaskState.PENDING_TRANSFER
            )
            # A rejected/uncertain receive has no provider task to resume.
            # Retrying it must create one replacement transfer; otherwise the
            # failed row is reused and the retry can never submit again.
            if task.get("failure_code") in {
                "share_receive_rejected", "share_unavailable_uncertain",
                "provider_unconfirmed", "duplicate_unresolved",
            }:
                # Keep the failed row until the worker performs its bounded
                # read-only reconciliation.  If the provider still has an
                # active receive task it can be resumed; otherwise the worker
                # supersedes this row and creates one replacement transfer.
                pass
            if len(retryable_group) > 1:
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
                                int(row["attempt_count"] or 0) + 1, now, row["id"],
                            ),
                        )
                        self._add_event_locked(
                            row["id"], row["subscription_id"], "retry",
                            TaskState.FAILED.value, resume.value,
                            (
                                "共享转存组已重置，本集重新选源并再问一次115"
                                if refused else
                                "共享转存组已重置，本集重新提交一次115转存"
                            )
                            if leader else
                            (
                                "共享转存组已重置，本集稍后跟着重新选源"
                                if refused else
                                "共享转存组已重置，本集等同一次115转存的结果"
                            ),
                        )
                return self.get_task(task_id)
            if refused or task.get("failure_code") in {
                "share_receive_rejected", "share_unavailable_uncertain",
                "provider_unconfirmed", "duplicate_unresolved",
            }:
                return self.transition(
                    task_id,
                    resume,
                    "retry",
                    "已安排一次重试，先换源；仍是这个分享就再问一次115"
                    if refused else
                    "已安排一次受控转存重试，先核验原转存结果",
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
        allowed = {
            TaskState.PENDING_SEARCH.value,
            TaskState.AWAITING_SELECTION.value,
            TaskState.PENDING_TRANSFER.value,
            TaskState.FAILED.value,
        }
        if task["state"] not in allowed:
            raise ValueError("当前阶段不能安全取消")
        return self.transition(
            task_id, TaskState.CANCELLED, "cancel", "用户取消了尚未执行的任务"
        )

    def events(self, task_id: str) -> List[Dict[str, Any]]:
        return self._render_events(task_id, self._event_rows(task_id))

    def progress_events(self, task_id: str) -> List[Dict[str, Any]]:
        """The timeline as the detail page reads it: only where the task moved.

        The full log is the audit trail and stays available; this is the part
        worth reading.  The filter runs on the raw cursor so a task that waited
        a month never builds the rows it is about to throw away.
        """
        return self._render_events(
            task_id, advancing_events(self._event_rows(task_id))
        )

    def _event_rows(self, task_id: str) -> Any:
        return self.conn.execute(
            "SELECT * FROM pipeline_event WHERE task_id = ? ORDER BY created_at ASC",
            (task_id,),
        )

    def _render_events(self, task_id: str, rows: Any) -> List[Dict[str, Any]]:
        transfer = self.conn.execute(
            """SELECT transfer.url AS transfer_url,
                      candidate.url AS candidate_url,
                      candidate.resource_id,
                      candidate.share_hash,
                      item.share_url AS resource_url,
                      origin.access_code
                 FROM pipeline_task task
               LEFT JOIN transfer_job transfer ON transfer.id = task.transfer_job_id
               LEFT JOIN resource_candidate candidate
                 ON candidate.id = task.selected_candidate_id
               LEFT JOIN resource_item item ON item.id = candidate.resource_id
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE task.id = ?""",
            (task_id,),
        ).fetchone()
        transfer_url = str(transfer["transfer_url"] or "") if transfer else ""
        source_url = ""
        access_code = None
        resource_id = None
        share_hash = None
        if transfer:
            source_url = str(
                transfer["resource_url"]
                or transfer["candidate_url"]
                or transfer_url
                or ""
            )
            resource_id = transfer["resource_id"]
            share_hash = transfer["share_hash"]
            access_code = str(transfer["access_code"] or "") or None
            source_url = canonical_share_url(
                source_url,
                access_code or transfer_url,
            )
        return [
            {
                **dict(row),
                "detail": self._legacy_transfer_detail(row["detail"], source_url),
                "shareUrl": source_url or None,
                "accessCode": access_code,
                "resourceId": resource_id,
                "shareHash": share_hash,
            }
            for row in rows
        ]

    @staticmethod
    def _legacy_transfer_detail(detail: Optional[str], transfer_url: str) -> Optional[str]:
        """Render old event wording and replace stale embedded share links."""
        if not detail:
            return detail
        magnet = transfer_url.lower().startswith("magnet:")
        if detail == "115 正在下载资源，下载完成后将继续处理":
            return (
                "115 正在离线下载磁力资源，下载完成后将继续处理"
                if magnet else "115 正在转存分享资源，转存完成后将继续处理"
            )
        if detail in {
            "已加入覆盖该集的共享季包转存，等待稳定后自动分发",
            "已加入整季转存，下载完成后将自动处理本集",
        }:
            return (
                "已加入整季离线下载，下载完成后将自动处理本集"
                if magnet else "已加入整季转存，转存完成后将自动处理本集"
            )
        if detail in {"转存文件已确认稳定", "转存已稳定"}:
            return "下载完成，已找到匹配文件" if magnet else "转存完成，已找到匹配文件"
        if detail.startswith("转存已稳定，但未找到"):
            return detail.replace("转存已稳定", "下载完成" if magnet else "转存完成", 1)
        if transfer_url:
            # Historical PanSou titles embedded the provider URL.  Keep the
            # event text readable, but make its link agree with the current
            # catalog alias instead of the stale host saved at selection time.
            import re
            detail = re.sub(
                r"https?://(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115cdn\.cn|115p\.com|anxia\.com)/s/[^\s，。；;]+",
                transfer_url,
                detail,
                flags=re.IGNORECASE,
            )
        return detail

    def last_event_detail(self, task_id: str) -> str:
        """这条任务时间线上最后一句话。走 (task_id, created_at DESC) 索引。"""

        row = self.conn.execute(
            """SELECT detail FROM pipeline_event WHERE task_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return str(row["detail"] or "") if row else ""

    def _add_event_locked(
        self,
        task_id: Optional[str],
        subscription_id: Optional[str],
        stage: str,
        from_state: Optional[str],
        to_state: Optional[str],
        detail: str,
        level: str = "info",
    ) -> None:
        self.conn.execute(
            """INSERT INTO pipeline_event
               (id, task_id, subscription_id, stage, from_state, to_state,
                level, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()), task_id, subscription_id, stage, from_state,
                to_state, level, detail, iso(),
            ),
        )

    def replace_candidates(self, task_id: str, candidates: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        now = iso()
        with self.conn:
            self.conn.execute("DELETE FROM resource_candidate WHERE task_id = ?", (task_id,))
            for candidate in candidates:
                self.conn.execute(
                    """INSERT OR IGNORE INTO resource_candidate
                       (id, task_id, title, url, transfer_type, url_hash, source, title_matched,
                        season_matched, episode_matched, high_confidence,
                        resolution, video_codec, dynamic_range, quality_score,
                        published_at, work_title, resource_id, origin_id, share_hash,
                        sources_json, match_reasons_json, auto_excluded, source_count,
                        coverage_kind, covered_episode_count, selected, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                    (
                        candidate.get("id") or str(uuid.uuid4()), task_id,
                        candidate["title"], candidate["url"],
                        candidate.get("transfer_type") or transfer_type_for_url(candidate["url"]),
                        resource_url_hash(candidate.get("health_url") or candidate["url"]),
                        candidate.get("source", "盘搜"),
                        int(candidate.get("title_matched", False)),
                        int(candidate.get("season_matched", False)),
                        int(candidate.get("episode_matched", False)),
                        int(candidate.get("high_confidence", False)),
                        candidate.get("resolution"), candidate.get("video_codec"),
                        candidate.get("dynamic_range"), int(candidate.get("quality_score") or 0),
                        candidate.get("published_at"), candidate.get("work_title"),
                        candidate.get("resource_id"), candidate.get("origin_id"),
                        candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                        json.dumps(candidate.get("sources") or [candidate.get("source", "盘搜")], ensure_ascii=False),
                        json.dumps(candidate.get("match_reasons") or [], ensure_ascii=False),
                        int(bool(candidate.get("auto_excluded"))),
                        int(candidate.get("source_count") or 1),
                        candidate.get("coverage_kind"),
                        int(candidate.get("coverage_episode_count") or 0),
                        now,
                    ),
                )
        return self.candidates(task_id)

    def wake_waiting_resources(
        self, tmdb_id: int, media_kind: str, season: Optional[int] = None
    ) -> int:
        """Wake only tasks whose local catalog may now contain a resource."""

        clauses = ["state = 'waiting_resource'", "tmdb_id = ?", "media_kind = ?"]
        params: List[Any] = [int(tmdb_id), media_kind]
        if media_kind == "tv" and season:
            clauses.append("season = ?")
            params.append(int(season))
        rows = self.conn.execute(
            f"SELECT id, subscription_id, state FROM pipeline_task WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        if not rows:
            return 0
        now = iso()
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """UPDATE pipeline_task SET state = 'pending_search', next_run_at = ?,
                       lease_until = NULL, updated_at = ? WHERE id = ?""",
                    (now, now, row["id"]),
                )
        # 这里不记事件。资源库每进一批新东西就唤醒一次，而绝大多数唤醒的结局
        # 是「还是没有」——记下来就是每隔几分钟往时间线里塞一句「重新匹配本地
        # 资源」。它说的是「我们又看了一眼」，不是「情况变了」，情况真变了下一
        # 步自己会说。这一句连同它前后那两句，曾经占了 pipeline_event 全表的
        # 99.5%（43.5 万行里的 43.4 万行）。
        return len(rows)

    def attach_transfer_for_covered_tasks(
        self,
        source_task_id: str,
        source_candidate_id: str,
        transfer_id: str,
        drive_id: str,
        message: str = "已加入整季转存，转存完成后将自动处理本集",
    ) -> List[str]:
        """Attach waiting sibling episodes to one accepted season-pack transfer.

        This never splits a merged video.  Every sibling still goes through the
        existing exact-file matcher after the shared transfer becomes stable;
        a non-segmented video therefore safely fails for manual handling.
        """

        source_task = self.get_task(source_task_id)
        if source_task["media_kind"] != "tv":
            return []
        candidate = self.conn.execute(
            """SELECT * FROM resource_candidate WHERE id = ? AND task_id = ?""",
            (source_candidate_id, source_task_id),
        ).fetchone()
        if not candidate or not candidate["resource_id"]:
            return []
        coverage_rows = self.conn.execute(
            """SELECT coverage.season, coverage.episode, coverage.coverage_kind
               FROM resource_media_binding binding
               JOIN catalog_media media ON media.id = binding.media_id
               JOIN resource_episode_coverage coverage ON coverage.binding_id = binding.id
               WHERE binding.resource_id = ? AND media.tmdb_id = ? AND media.media_kind = 'tv'
                 AND binding.match_state IN ('auto', 'confirmed')
                 AND binding.confidence >= 90""",
            (candidate["resource_id"], int(source_task["tmdb_id"])),
        ).fetchall()
        coverage = {
            (int(row["season"]), int(row["episode"])): row["coverage_kind"]
            for row in coverage_rows
        }
        if not coverage:
            return []
        siblings = self.conn.execute(
            """SELECT * FROM pipeline_task
               WHERE subscription_id = ? AND id != ?
                 AND state IN ('pending_search', 'waiting_resource')
               ORDER BY season, episode""",
            (source_task["subscription_id"], source_task_id),
        ).fetchall()
        now = iso()
        attached: List[str] = []
        with self.conn:
            for sibling in siblings:
                key = (int(sibling["season"]), int(sibling["episode"]))
                # 整季通配只认 ``season_pack``。``season`` 只说明读出了季号，
                # 拿它把整季的兄弟任务全挂到同一个包上，等于替没读到的集打包票。
                if key not in coverage and coverage.get((key[0], 0)) != "season_pack":
                    continue
                clone_id = str(uuid.uuid4())
                self.conn.execute(
                    "DELETE FROM resource_candidate WHERE task_id = ?", (sibling["id"],)
                )
                self.conn.execute(
                    """INSERT INTO resource_candidate
                       (id, task_id, title, url, transfer_type, url_hash, source, title_matched,
                        season_matched, episode_matched, high_confidence,
                        resolution, video_codec, dynamic_range, quality_score,
                        published_at, work_title, resource_id, origin_id, share_hash,
                        sources_json, match_reasons_json, auto_excluded, source_count,
                        coverage_kind, covered_episode_count, selected, created_at)
                       SELECT ?, ?, title, url, transfer_type, url_hash, source, title_matched,
                              season_matched, episode_matched, high_confidence,
                              resolution, video_codec, dynamic_range, quality_score,
                              published_at, work_title, resource_id, origin_id, share_hash,
                              sources_json, match_reasons_json, auto_excluded, source_count,
                              coverage_kind, covered_episode_count, 1, ?
                         FROM resource_candidate WHERE id = ?""",
                    (clone_id, sibling["id"], now, source_candidate_id),
                )
                updated_link = self.conn.execute(
                    """UPDATE transfer_job_task SET transfer_job_id = ?
                       WHERE task_id = ?""",
                    (transfer_id, sibling["id"]),
                )
                if updated_link.rowcount == 0:
                    self.conn.execute(
                        """INSERT OR IGNORE INTO transfer_job_task(transfer_job_id, task_id)
                           VALUES (?, ?)""",
                        (transfer_id, sibling["id"]),
                    )
                self.conn.execute(
                    """UPDATE pipeline_task SET state = 'transferring',
                       selected_candidate_id = ?, forced_candidate_id = NULL,
                       transfer_job_id = ?, cloud_drive_id = ?, next_run_at = ?,
                       lease_until = NULL, updated_at = ? WHERE id = ?""",
                    (clone_id, transfer_id, drive_id, now, now, sibling["id"]),
                )
                self._add_event_locked(
                    sibling["id"], sibling["subscription_id"], "transfer", sibling["state"],
                    "transferring", message,
                )
                attached.append(sibling["id"])
        return attached

    def candidates(self, task_id: str, internal: bool = False) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT candidate.*, health.state AS link_state, health.summary AS link_summary,
                      health.checked_at AS link_checked_at, health.expires_at AS link_expires_at,
                      health.cache_hit AS link_cache_hit,
                      origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_link_health health ON health.url_hash = candidate.url_hash
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.task_id = ?
               -- 自动选源取的就是这一列的第一条，界面上排在最前的那张卡片必须
               -- 是同一条，否则「为什么选了它」在页面上讲不通。发布时间是排序
               -- 里真正的平局裁判：画质和来源数相同时取最新的一版。
               ORDER BY high_confidence DESC, quality_score DESC,
                        source_count DESC, COALESCE(candidate.published_at, '') DESC,
                        created_at ASC""",
            (task_id,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for key in ("title_matched", "season_matched", "episode_matched", "high_confidence", "selected", "link_cache_hit", "auto_excluded"):
                item[key] = bool(item[key])
            for source_key in ("sources_json", "match_reasons_json"):
                public_key = source_key.removesuffix("_json")
                try:
                    item[public_key] = json.loads(item.pop(source_key) or "[]")
                except json.JSONDecodeError:
                    item[public_key] = []
            item["access_code_configured"] = bool(item.get("_access_code"))
            item["access_code"] = str(item.get("_access_code") or "") or None
            item["share_url"] = canonical_share_url(
                str(item.get("url") or ""),
                str(item.get("access_code") or ""),
            )
            item["shareURL"] = item["share_url"]
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(item.get("url") or "")
            if item["transfer_type"] != "share":
                item["access_code"] = None
                item["access_code_configured"] = False
                item["share_url"] = item.get("url") or ""
                item["shareURL"] = item["share_url"]
            item["transferType"] = item["transfer_type"]
            item["transferLabel"] = transfer_label(item["transfer_type"])
            item["transfer_url"] = item["share_url"]
            item["transferUrl"] = item["share_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["link_state"] = "not_applicable"
                item["linkState"] = "not_applicable"
            if not internal:
                item.pop("_access_code", None)
            result.append(item)
        if not internal:
            # Only the UI needs the normalized name; the engine matches on
            # url_hash and would just pay for the extra queries.
            self._attach_display_names(result)
        return result

    def _attach_display_names(self, items: List[Dict[str, Any]]) -> None:
        """Name candidates the way the resource library names the same item.

        The stored title is the provider's raw caption; the catalog already
        derives "剧名（年份）· S01E05" from the structured binding.
        """
        profiles = self.catalog.display_profiles_for(
            [item.get("resource_id") for item in items]
        )
        if not profiles:
            return
        for item in items:
            profile = profiles.get(str(item.get("resource_id") or ""))
            if not profile:
                continue
            for key in ("displayName", "displayTitle", "coverageLabel", "structuredKind"):
                item[key] = profile.get(key)

    def link_health_for(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        hashes = list(dict.fromkeys(resource_url_hash(url) for url in urls))
        if not hashes:
            return {}
        marks = ",".join("?" for _ in hashes)
        rows = self.conn.execute(
            f"SELECT * FROM resource_link_health WHERE url_hash IN ({marks})", hashes
        ).fetchall()
        return {row["url_hash"]: dict(row) for row in rows}

    def cache_link_health(self, checks: Sequence[Dict[str, Any]]) -> None:
        if not checks:
            return
        now = iso()
        with self.conn:
            for check in checks:
                self.conn.execute(
                    """INSERT INTO resource_link_health
                       (url_hash, state, summary, checked_at, expires_at, cache_hit, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(url_hash) DO UPDATE SET state=excluded.state,
                         summary=excluded.summary, checked_at=excluded.checked_at,
                         expires_at=excluded.expires_at, cache_hit=excluded.cache_hit,
                         updated_at=excluded.updated_at""",
                    (resource_url_hash(check["url"]), check["state"], check.get("summary"),
                     check.get("checked_at") or now, check.get("expires_at"),
                     int(bool(check.get("cache_hit"))), now),
                )

    def active_link_health(self, url: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT * FROM resource_link_health WHERE url_hash = ?
               AND (expires_at IS NULL OR expires_at > ?)""", (resource_url_hash(url), iso())
        ).fetchone()
        return dict(row) if row else None

    def dead_link_verdicts(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """这几条链接里，哪些刚被判定失效——只算判定还没过期的。

        ``select_candidate`` 拿这一列挡下已确认失效的分享，所以排名也不该把它们
        端上来：排出来的第一名如果正好是刚被判死的那条，自动选中当场抛错。判定
        自己会过期，过期之后这里就不再拦——这和「永久失效」是两件事，后者要
        PanSou 和 115 都说话才算。

        整行返回而不只是一个名单，是因为判定什么时候过期决定了任务什么时候该再
        醒来：等的是一个到点自己失效的结论，就该把闹钟定在那个点上。
        """

        hashes = list(dict.fromkeys(resource_url_hash(url) for url in urls))
        if not hashes:
            return {}
        marks = ",".join("?" for _ in hashes)
        rows = self.conn.execute(
            f"""SELECT * FROM resource_link_health
                 WHERE url_hash IN ({marks}) AND state = 'bad'
                   AND (expires_at IS NULL OR expires_at > ?)""",
            (*hashes, iso()),
        ).fetchall()
        return {row["url_hash"]: dict(row) for row in rows}

    def ingest_notices_due(
        self, quiet_seconds: int = 120, max_hold_seconds: int = 600,
    ) -> List[List[Dict[str, Any]]]:
        """还没播报过的入库任务，按作品分组，只交出已经安静下来的那几组。

        一部作品的集是成批到的——生产库里同一部作品相邻两集的完成间隔有
        106/112 次落在 60 秒内，再往上直接跳到 6 分半，中间是空的。所以
        「这一批到齐了」的判据就是它安静了：最后一集入库满 ``quiet_seconds``
        才播报，还在往里掉集就再等一轮。

        ``max_hold_seconds`` 是兜底。万一哪部作品一直以略短于静默窗的节奏
        滴入，这一批不能就此永远攒下去。真实数据上它不会触发。
        """
        quiet = iso(utcnow() - timedelta(seconds=quiet_seconds))
        hold = iso(utcnow() - timedelta(seconds=max_hold_seconds))
        state = TaskState.COMPLETED.value
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.conn.execute(
            """SELECT * FROM pipeline_task
                WHERE state = ? AND notified_at IS NULL
                  AND subscription_id IN (
                      SELECT subscription_id FROM pipeline_task
                       WHERE state = ? AND notified_at IS NULL
                       GROUP BY subscription_id
                      HAVING MAX(updated_at) <= ? OR MIN(updated_at) <= ?
                  )
                ORDER BY subscription_id, season, episode""",
            (state, state, quiet, hold),
        ).fetchall():
            groups.setdefault(row["subscription_id"], []).append(dict(row))
        return list(groups.values())

    def mark_ingest_notified(self, task_ids: Sequence[str]) -> int:
        """把这一批标成已播报——发没发出去都要标。

        通知开关关着的时候也标。否则等哪天打开，攒了几个月的历史会被当成新
        消息一次涌出来，而那正是 v57 回填已经挡过一次的事。
        """
        ids = [str(value) for value in task_ids]
        if not ids:
            return 0
        slots = ", ".join("?" for _ in ids)
        with self.conn:
            return self.conn.execute(
                f"UPDATE pipeline_task SET notified_at = ? WHERE id IN ({slots})",
                (iso(), *ids),
            ).rowcount

    def prune_task_events(self, days: int) -> int:
        """删掉过了保留期的任务时间线。``days <= 0`` 表示永久保留。

        两条限制缺一不可：

        * 只删**已终结**任务（入库 / 收编 / 取消）的事件。一个还在跑的任务，
          它的时间线就是排查现场——按时间一刀切会把卡了 40 天的任务的头 10 天
          删掉，而那 10 天正是它卡住的原因。
        * 任务行本身一行不动。它是媒体履历（状态、云端路径、入库时间），
          这里丢掉的只是它的分步过程。
        """
        if days <= 0:
            return 0
        cutoff = iso(utcnow() - timedelta(days=days))
        with self.conn:
            return self.conn.execute(
                f"""DELETE FROM pipeline_event
                     WHERE created_at < ?
                       AND task_id IN (
                           SELECT id FROM pipeline_task
                            WHERE state IN {SETTLED_STATE_SQL}
                       )""",
                (cutoff,),
            ).rowcount

    def prune_link_health(self) -> int:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            result = self.conn.execute(
                "DELETE FROM resource_link_health WHERE expires_at IS NOT NULL AND expires_at < ?", (cutoff,)
            )
        return result.rowcount

    def save_pansou_runtime(self, **values: Any) -> None:
        columns = {"id": 1, **values}
        names = ", ".join(columns)
        slots = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{key}=excluded.{key}" for key in columns if key != "id")
        with self.conn:
            self.conn.execute(
                f"INSERT INTO pansou_runtime_state ({names}) VALUES ({slots}) ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(columns.values()),
            )

    def pansou_runtime(self) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM pansou_runtime_state WHERE id = 1").fetchone()
        return dict(row) if row else {}

    def sanitize_candidates(self) -> Dict[str, int]:
        """Remove legacy PanSou results produced without a matching title.

        Earlier clients retried unsupported query parameter names, causing the
        PanSou service to return its global feed. Tasks left without a usable
        candidate are safely returned to search instead of exposing that feed.
        """
        invalid_clause = """title_matched = 0 OR EXISTS (
            SELECT 1 FROM resource_item item
            WHERE item.share_hash = resource_candidate.share_hash
              AND item.permanent_state IS NOT NULL
        ) OR (
            resource_id IS NULL AND url_hash IN (
                SELECT transfer.url_hash FROM transfer_job transfer
                JOIN transfer_job_task link ON link.transfer_job_id = transfer.id
                JOIN pipeline_task task ON task.id = link.task_id
                WHERE transfer.state = 'failed'
                  AND (
                    transfer.failure_code IN ('share_invalid', 'share_expired', 'share_cancelled')
                    OR task.failure_code = 'share_invalid'
                  )
            )
        )"""
        invalid_selected = {
            row["task_id"]
            for row in self.conn.execute(
                f"SELECT task_id FROM resource_candidate WHERE selected = 1 AND ({invalid_clause})"
            ).fetchall()
        }
        deleted = int(self.conn.execute(
            f"SELECT COUNT(*) AS count FROM resource_candidate WHERE {invalid_clause}"
        ).fetchone()["count"])
        requeued = 0
        now = iso()
        with self.conn:
            self.conn.execute(f"DELETE FROM resource_candidate WHERE {invalid_clause}")
            empty_waiting = {
                row["id"]
                for row in self.conn.execute(
                    """SELECT p.id FROM pipeline_task p
                       WHERE p.state = 'awaiting_selection'
                         AND NOT EXISTS (
                           SELECT 1 FROM resource_candidate c WHERE c.task_id = p.id
                         )"""
                ).fetchall()
            }
            for task_id in empty_waiting | invalid_selected:
                row = self.conn.execute(
                    "SELECT * FROM pipeline_task WHERE id = ?", (task_id,)
                ).fetchone()
                if not row:
                    continue
                state = row["state"]
                if state in {"awaiting_selection", "pending_transfer"}:
                    self.conn.execute(
                        """UPDATE pipeline_task SET state = 'pending_search',
                           selected_candidate_id = NULL, lease_until = NULL,
                           failure_stage = NULL, failure_code = NULL,
                           failure_detail = NULL, retryable = 0,
                           next_run_at = ?, updated_at = ? WHERE id = ?""",
                        (now, now, task_id),
                    )
                    self._add_event_locked(
                        task_id, row["subscription_id"], "search", state,
                        "pending_search", "已清理与媒体标题无关的历史候选，重新搜索",
                    )
                    requeued += 1
                elif state == "failed":
                    self.conn.execute(
                        """UPDATE pipeline_task SET selected_candidate_id = NULL,
                           resume_state = 'pending_search', updated_at = ? WHERE id = ?""",
                        (now, task_id),
                    )
                elif state == "transferring":
                    self.conn.execute(
                        """UPDATE pipeline_task SET state = 'failed', selected_candidate_id = NULL,
                           failure_stage = 'transfer', failure_code = 'candidate_invalid',
                           failure_detail = '所选资源与媒体标题不匹配', retryable = 1,
                           resume_state = 'pending_search', lease_until = NULL, updated_at = ?
                           WHERE id = ?""",
                        (now, task_id),
                    )
                    self._add_event_locked(
                        task_id, row["subscription_id"], "transfer", state,
                        "failed", "所选资源与媒体标题不匹配，已停止任务", "error",
                    )
        return {"deleted": deleted, "requeued": requeued}

    def known_invalid_resource(self, url: str) -> bool:
        digest = resource_share_hash(url)
        row = self.conn.execute(
            """SELECT 1
               WHERE EXISTS (
                   SELECT 1 FROM resource_item item
                   WHERE item.share_hash = ? AND item.permanent_state IS NOT NULL
               ) OR (
                   NOT EXISTS (
                       SELECT 1 FROM resource_item item WHERE item.share_hash = ?
                   ) AND EXISTS (
                       SELECT 1 FROM transfer_job transfer
                       WHERE COALESCE(transfer.share_hash, transfer.url_hash) = ?
                         AND transfer.state = 'failed'
                         AND (
                             transfer.failure_code IN (
                                 'share_invalid', 'share_expired', 'share_cancelled'
                             ) OR EXISTS (
                                 SELECT 1 FROM transfer_job_task link
                                 JOIN pipeline_task task ON task.id = link.task_id
                                 WHERE link.transfer_job_id = transfer.id
                                   AND task.failure_code = 'share_invalid'
                             )
                         )
                   )
               )""",
            (digest, digest, digest),
        ).fetchone()
        return row is not None

    def known_invalid_resources(self, urls: Sequence[str]) -> Set[str]:
        digests = list(dict.fromkeys(resource_share_hash(url) for url in urls))
        if not digests:
            return set()
        marks = ",".join("?" for _ in digests)
        rows = self.conn.execute(
            f"""SELECT item.share_hash
                FROM resource_item item
                WHERE item.share_hash IN ({marks})
                  AND item.permanent_state IS NOT NULL
                UNION
                SELECT DISTINCT COALESCE(transfer.share_hash, transfer.url_hash)
                FROM transfer_job transfer
                WHERE COALESCE(transfer.share_hash, transfer.url_hash) IN ({marks})
                  AND transfer.state = 'failed'
                  AND (
                      transfer.failure_code IN (
                          'share_invalid', 'share_expired', 'share_cancelled'
                      ) OR EXISTS (
                          SELECT 1 FROM transfer_job_task link
                          JOIN pipeline_task task ON task.id = link.task_id
                          WHERE link.transfer_job_id = transfer.id
                            AND task.failure_code = 'share_invalid'
                      )
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM resource_item item
                      WHERE item.share_hash =
                            COALESCE(transfer.share_hash, transfer.url_hash)
                  )""",
            (*digests, *digests),
        ).fetchall()
        return {row["share_hash"] for row in rows}

    def select_candidate(self, task_id: str, candidate_id: str, force: bool = False) -> Dict[str, Any]:
        candidate = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.id = ? AND candidate.task_id = ?""",
            (candidate_id, task_id),
        ).fetchone()
        if candidate is None:
            raise KeyError(candidate_id)
        transfer_type = candidate["transfer_type"] or transfer_type_for_url(candidate["url"])
        health = None if transfer_type != "share" else self.active_link_health(
            resource_url_with_access(candidate["url"], candidate["_access_code"])
        )
        if transfer_type == "share" and health and health["state"] == "bad":
            raise ValueError("已确认失效的分享链接不能转存")
        with self.conn:
            self.conn.execute("UPDATE resource_candidate SET selected = 0 WHERE task_id = ?", (task_id,))
            self.conn.execute("UPDATE resource_candidate SET selected = 1 WHERE id = ?", (candidate_id,))
        target = TaskState.PENDING_TRANSFER
        return self.transition(
            task_id,
            target,
            "search",
            "已选择资源",
            {"selected_candidate_id": candidate_id, "forced_candidate_id": candidate_id if force else None},
            utcnow(),
        )

    def selected_candidate(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code,
                      origin.season_guessed AS season_guessed
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.task_id = ? AND candidate.selected = 1 LIMIT 1""",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        # 检索出来的候选把访问码存在来源上，人工粘进来的那条没有来源，访问码
        # 只存在于 URL 自己身上。两个地方都读，是因为转存链路只认 transfer_url
        # ——少了访问码，115 会拿「请输入访问码」把整个转存挡回来。
        result["access_code"] = (
            str(result.get("_access_code") or "").strip()
            or resource_access_code(result["url"])
            or None
        )
        result["transfer_url"] = resource_url_with_access(
            result["url"], result["access_code"]
        )
        result["transfer_type"] = result.get("transfer_type") or transfer_type_for_url(result["url"])
        result.pop("_access_code", None)
        return result

    def completed_transfer_for(
        self, url: str, drive_id: str, target_dir: str,
    ) -> Optional[Dict[str, Any]]:
        """The finished receive this resource already has on this drive.

        A season pack is received once and read many times, so a sibling
        episode is meant to find this record and take its own file out of
        it.  Whether the record still answers a given task is not something
        this layer can tell -- the caller matches it against the task and
        decides, see `find_or_create_transfer(reuse_completed=...)`.
        """
        finished = self.completed_transfers_for(url, drive_id, target_dir)
        return finished[0] if finished else None

    def completed_transfers_for(
        self, url: str, drive_id: str, target_dir: str,
    ) -> List[Dict[str, Any]]:
        """每一次收完的同分享转存，新的在前。

        同一个分享可以被收进来不止一次：先按人挑的那一集收一次窄的，后来又
        整包收一次。只看最新的那一条，窄的那次会把整包挡在后面——任务在里面
        找不到自己的一集，就当作「没有现成的」，转头再去敲一次 115。谁手里
        真有这一集，得让调用方一条条比过去。
        """
        rows = self.conn.execute(
            """SELECT id FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
                 AND target_dir = ? AND transfer_type = ? AND state = 'completed'
               ORDER BY updated_at DESC""",
            (
                resource_share_hash(url), drive_id, target_dir,
                transfer_type_for_url(url),
            ),
        ).fetchall()
        return [self.get_transfer(row["id"]) for row in rows]

    def create_manual_transfer(
        self,
        url: str,
        drive_id: str,
        target_dir: str,
        task_ids: Sequence[str],
        file_ids: Sequence[str],
    ) -> Dict[str, Any]:
        """Open a receive that will take only ``file_ids`` out of ``url``.

        This is the hand-pasted pack: the person picked the episodes, so no
        candidate ranking, link health or resource record is involved.  The
        record is left in ``pending`` on purpose -- ``PipelineEngine`` owns
        every request to 115, and submitting from a request handler would
        bypass its baseline snapshot, its deadline and its error handling.

        A share already being received cannot take more files: 115 was told
        what to send before this selection existed, so saying so is better
        than silently attaching episodes to a receive that will never carry
        them.  A receive that is still pending but was opened by the search
        flow is refused for the mirror-image reason -- merging into it would
        narrow a whole-pack receive down to this selection.

        The lookup key is the one the transfer's unique index uses (link,
        drive and target directory), so the row created here is the row
        ``find_or_create_transfer`` finds when the engine picks the task up.
        """

        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        transfer_type = transfer_type_for_url(url)
        row = self.conn.execute(
            """SELECT * FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
                 AND target_dir = ? AND transfer_type = ?
                 AND state NOT IN ('completed', 'failed', 'cancelled')
               LIMIT 1""",
            (share_digest, drive_id, target_dir, transfer_type),
        ).fetchone()
        selected = [str(item).strip() for item in file_ids if str(item).strip()]
        if not selected:
            raise ValueError("没有选择任何文件")
        now = iso()
        with self.conn:
            if row is None:
                transfer_id = str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO transfer_job
                       (id, url, url_hash, share_hash, drive_id, target_dir,
                        transfer_type, state, selected_file_ids_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        transfer_id, url, digest, share_digest, drive_id,
                        target_dir, transfer_type,
                        json.dumps(selected, ensure_ascii=False), now, now,
                    ),
                )
            else:
                if row["state"] != "pending":
                    raise TransferAlreadySubmittedError(
                        "这个链接的转存正在进行中，等它完成后才能再补其他集"
                    )
                try:
                    existing = json.loads(row["selected_file_ids_json"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    existing = []
                if not existing:
                    raise TransferAlreadySubmittedError(
                        "这个链接已经排了一次全量转存，等它完成后再来补集"
                    )
                transfer_id = row["id"]
                merged = list(dict.fromkeys([*existing, *selected]))
                self.conn.execute(
                    """UPDATE transfer_job SET selected_file_ids_json = ?,
                              updated_at = ? WHERE id = ?""",
                    (json.dumps(merged, ensure_ascii=False), now, transfer_id),
                )
            for task_id in task_ids:
                self.conn.execute(
                    "DELETE FROM transfer_job_task WHERE task_id = ? AND transfer_job_id != ?",
                    (task_id, transfer_id),
                )
                self.conn.execute(
                    "INSERT OR IGNORE INTO transfer_job_task (transfer_job_id, task_id) VALUES (?, ?)",
                    (transfer_id, task_id),
                )
                self.conn.execute(
                    """UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?,
                              updated_at = ? WHERE id = ?""",
                    (transfer_id, drive_id, now, task_id),
                )
        return self.get_transfer(transfer_id)

    def attach_manual_candidate(
        self,
        task_id: str,
        url: str,
        title: str,
        *,
        work_title: Optional[str] = None,
        evidence_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Point one waiting episode at a hand-pasted link and queue its receive.

        The candidate row exists so the rest of the transfer path -- which
        reads the link, the access code and the transfer type off the selected
        candidate -- keeps working unchanged.  It is task-local: no resource
        record is written, because nothing here was discovered, ranked or
        health-checked, and putting it in the catalog would offer it to
        episodes nobody chose it for.

        ``forced_candidate_id`` is set for the same reason it exists: a person
        looked at the pack's contents and said yes, so the PanSou link gate has
        nothing left to decide.

        四个匹配标志从前是硬写的 1。它们描述的是「自动比对得出了什么」，人工
        链接上没有比对过任何东西，写 1 就是替一次没发生的比对签字——界面上一
        排勾，八仙那次正是这么一路绿灯转存回一部《遮天》的。现在只认
        ``evidence_title``：那是**外面**给的名字（手动补集里人挑中的那个文件
        名），拿它跟订阅标题和本集季集实打实比一次。没有外部证据就四个都记 0，
        这不挡任何事——候选是被指定选中的——只是不再谎称比对过。
        """

        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        transfer_type = transfer_type_for_url(url)
        row = self.conn.execute(
            "SELECT id FROM resource_candidate WHERE task_id = ? AND url_hash = ?",
            (task_id, digest),
        ).fetchone()
        candidate_id = row["id"] if row else str(uuid.uuid4())
        task_row = self.get_task(task_id)
        titles = [value for value in (work_title, task_row.get("title")) if value]
        verdict = (
            CandidateMatcher.evaluate(
                evidence_title, titles,
                int(task_row.get("season") or 0), int(task_row.get("episode") or 0),
                str(task_row.get("media_kind") or "tv"),
            )
            if evidence_title and titles
            else {
                "title_matched": False, "season_matched": False,
                "episode_matched": False, "high_confidence": False,
            }
        )
        flags = tuple(
            int(bool(verdict[key])) for key in (
                "title_matched", "season_matched", "episode_matched", "high_confidence",
            )
        )
        now = iso()
        with self.conn:
            if row is None:
                self.conn.execute(
                    """INSERT INTO resource_candidate
                       (id, task_id, title, url, transfer_type, url_hash,
                        share_hash, source, title_matched, season_matched,
                        episode_matched, high_confidence, work_title,
                        selected, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, '人工链接', ?, ?, ?, ?, ?, 1, ?)""",
                    (
                        candidate_id, task_id, title[:200], url, transfer_type,
                        digest, share_digest, *flags, work_title, now,
                    ),
                )
            else:
                self.conn.execute(
                    """UPDATE resource_candidate
                       SET title = ?, selected = 1, title_matched = ?,
                           season_matched = ?, episode_matched = ?,
                           high_confidence = ?
                       WHERE id = ?""",
                    (title[:200], *flags, candidate_id),
                )
            self.conn.execute(
                "UPDATE resource_candidate SET selected = 0 WHERE task_id = ? AND id != ?",
                (task_id, candidate_id),
            )
        if TaskState(task_row["state"]) == TaskState.WAITING_RESOURCE:
            # 等待资源 cannot reach 待转存 in one step, and the intermediate
            # state is the honest description of what just happened: a source
            # is on the table and someone picked it.
            self.transition(
                task_id, TaskState.AWAITING_SELECTION, "search",
                "已收到手动提供的分享链接",
            )
        return self.transition(
            task_id,
            TaskState.PENDING_TRANSFER,
            "search",
            f"手动指定分享中的文件：{title}"[:200],
            {
                "selected_candidate_id": candidate_id,
                "forced_candidate_id": candidate_id,
            },
            utcnow(),
        )

    def find_or_create_transfer(
        self, task_id: str, url: str, drive_id: str, target_dir: str,
        *, reuse_unconfirmed_failure: bool = True, reuse_completed: bool = True,
        reuse_transfer_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        transfer_type = transfer_type_for_url(url)
        row = self.conn.execute(
            # 未确认的失败记录可以被重试接手——但同一分享、同一目录后来已经转存
            # 成功，就说明那次接收其实完成了，这条失败只是履历。留着它，新任务
            # 会先撞上一句「没有确认成功」，永远读不到旁边那份现成的结果。
            #
            # share_not_receivable 不一样：它是 115 对这个分享给过的明确答复，不是
            # 「没问出结果」。十集任务选中同一个包，第一集问完之后剩下九集不必再
            # 各问一遍——同样的分享、同样的目录，答案不会变。但它也不是永久判决,
            # 115 隔一阵子会改口，所以只在这句话还新鲜的时候共享；过了窗口就让下
            # 一个任务重新问一次。
            """SELECT * FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
                 AND target_dir = ? AND transfer_type = ?
               AND (
                 state NOT IN ('completed', 'failed', 'cancelled') OR
                 (? = 1 AND state = 'failed'
                  AND (
                    failure_code IN
                      ('share_receive_rejected', 'share_unavailable_uncertain',
                       'provider_unconfirmed', 'duplicate_unresolved')
                    OR (failure_code = 'share_not_receivable' AND updated_at >= ?)
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM transfer_job done
                    WHERE COALESCE(done.share_hash, done.url_hash) = ?
                      AND done.drive_id = ? AND done.target_dir = ?
                      AND done.transfer_type = ? AND done.state = 'completed'
                  ))
               ) LIMIT 1""",
            (
                share_digest, drive_id, target_dir, transfer_type,
                int(reuse_unconfirmed_failure),
                iso(utcnow() - SHARED_NOT_RECEIVABLE_WINDOW),
                share_digest, drive_id, target_dir, transfer_type,
            ),
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                """SELECT transfer.* FROM transfer_job transfer
                   WHERE COALESCE(transfer.share_hash, transfer.url_hash) = ?
                     AND transfer.drive_id = ? AND transfer.target_dir = ?
                     AND transfer.transfer_type = ?
                     AND (
                       (? = 1 AND transfer.state = 'completed') OR (
                       transfer.state = 'failed' AND (
                         EXISTS (
                             SELECT 1 FROM resource_item item
                             WHERE item.share_hash =
                                   COALESCE(transfer.share_hash, transfer.url_hash)
                               AND item.permanent_state IS NOT NULL
                         ) OR (
                             NOT EXISTS (
                                 SELECT 1 FROM resource_item item
                                 WHERE item.share_hash =
                                       COALESCE(transfer.share_hash, transfer.url_hash)
                             ) AND (
                                 transfer.failure_code IN (
                                     'share_invalid', 'share_expired', 'share_cancelled'
                                 ) OR EXISTS (
                                     SELECT 1 FROM transfer_job_task link
                                     JOIN pipeline_task task ON task.id = link.task_id
                                     WHERE link.transfer_job_id = transfer.id
                                       AND task.failure_code = 'share_invalid'
                                 )
                             )
                         )
                       )
                       )
                     )
                   ORDER BY CASE WHEN transfer.id = ? THEN 0 ELSE 1 END,
                            CASE transfer.state WHEN 'completed' THEN 0 ELSE 1 END,
                            transfer.updated_at DESC LIMIT 1""",
                (
                    share_digest, drive_id, target_dir, transfer_type,
                    int(reuse_completed), reuse_transfer_id or "",
                ),
            ).fetchone()
        now = iso()
        # 一次手工补集只想收分享里的那几集。替换掉失败的转存记录时若不把这份
        # 名单带过去，重试会悄悄放大成整包转存——用户挑的那一下就白挑了。
        inherited = self._inherited_file_selection(
            task_id, share_digest, drive_id, target_dir, transfer_type,
        )
        with self.conn:
            if row is None:
                transfer_id = str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO transfer_job
                       (id, url, url_hash, share_hash, drive_id, target_dir,
                        transfer_type, state, selected_file_ids_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        transfer_id, url, digest, share_digest, drive_id,
                        target_dir, transfer_type, inherited, now, now,
                    ),
                )
            else:
                transfer_id = row["id"]
            # A task may be retried after a transient transfer failure. Its
            # one-to-one link must follow the replacement job, while other
            # episode tasks can continue sharing the previous season-pack job.
            self.conn.execute(
                "DELETE FROM transfer_job_task WHERE task_id = ? AND transfer_job_id != ?",
                (task_id, transfer_id),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO transfer_job_task (transfer_job_id, task_id) VALUES (?, ?)",
                (transfer_id, task_id),
            )
            self.conn.execute(
                "UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?, updated_at = ? WHERE id = ?",
                (transfer_id, drive_id, now, task_id),
            )
        return self.get_transfer(transfer_id)

    def _inherited_file_selection(
        self, task_id: str, share_digest: str, drive_id: str,
        target_dir: str, transfer_type: str,
    ) -> Optional[str]:
        """这个任务上一次转存挑中的文件，前提是换的还是同一个分享。

        只在同一分享、同一云盘、同一目标目录之间继承：换了任何一项，这份
        文件 id 名单说的就不是同一批文件了。整包转存本来就没有名单，继承
        回来的仍然是空，行为不变。
        """

        row = self.conn.execute(
            """SELECT transfer.selected_file_ids_json AS selection,
                      (SELECT COUNT(*) FROM transfer_job_task link
                       WHERE link.transfer_job_id = transfer.id) AS tasks
               FROM pipeline_task task
               JOIN transfer_job transfer ON transfer.id = task.transfer_job_id
               WHERE task.id = ?
                 AND COALESCE(transfer.share_hash, transfer.url_hash) = ?
                 AND transfer.drive_id = ? AND transfer.target_dir = ?
                 AND transfer.transfer_type = ?""",
            (task_id, share_digest, drive_id, target_dir, transfer_type),
        ).fetchone()
        if not row or not row["selection"]:
            return None
        try:
            selected = json.loads(row["selection"])
        except json.JSONDecodeError:
            return None
        if not isinstance(selected, list) or not selected:
            return None
        if len(selected) < int(row["tasks"] or 0):
            # 名单比挂在这条转存上的任务还短，它就不可能是这一组人挑的——这个
            # 任务只是后来并进来的，挑的是别人的文件。带着它去替换，115 会照单
            # 收下别人那几个，本任务再在结果里找不到自己的一集。宁可不继承。
            return None
        return json.dumps(
            [str(item) for item in selected], ensure_ascii=False
        )

    def get_transfer(self, transfer_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM transfer_job WHERE id = ?", (transfer_id,)).fetchone()
        if row is None:
            raise KeyError(transfer_id)
        result = dict(row)
        for key in (
            "submit_result_json", "discovered_files_json",
            "provider_file_refs_json", "selected_file_ids_json",
        ):
            try:
                result[key.removesuffix("_json")] = json.loads(result.get(key) or "null")
            except json.JSONDecodeError:
                result[key.removesuffix("_json")] = None
        return result

    def tasks_for_transfer(self, transfer_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT task.* FROM pipeline_task task
               JOIN transfer_job_task link ON link.task_id = task.id
               WHERE link.transfer_job_id = ? ORDER BY task.season, task.episode""",
            (transfer_id,),
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def update_transfer(self, transfer_id: str, **fields: Any) -> Dict[str, Any]:
        values = dict(fields)
        if values.get("state") in TERMINAL_TRANSFER_STATES and "receive_phase" not in values:
            # A transfer that has stopped is not still waiting to be received.
            # Six failure branches used to leave the phase reading 'submitted'
            # forever; carrying the state across keeps the two from drifting
            # apart again the next time a branch is added.
            values["receive_phase"] = values["state"]
        for key in (
            "submit_result", "discovered_files", "provider_file_refs",
            "selected_file_ids",
        ):
            if key in values:
                values[f"{key}_json"] = json.dumps(values.pop(key), ensure_ascii=False)
        values["updated_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in values)
        with self.conn:
            self.conn.execute(
                f"UPDATE transfer_job SET {columns} WHERE id = ?",
                (*values.values(), transfer_id),
            )
        return self.get_transfer(transfer_id)


class SnapshotStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def replace_emby_snapshot(
        self,
        server_id: str,
        media: Sequence[Dict[str, Any]],
        episodes: Sequence[Dict[str, Any]],
    ) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM emby_episode_snapshot WHERE server_id = ?", (server_id,))
            self.conn.execute("DELETE FROM emby_media_snapshot WHERE server_id = ?", (server_id,))
            for item in media:
                self.conn.execute(
                    """INSERT INTO emby_media_snapshot
                       (id, server_id, library_id, library_name, emby_item_id,
                        tmdb_id, title, kind, category, poster_url, overview,
                        production_year, runtime_minutes, path, synced_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.get("id") or str(uuid.uuid4()), server_id, item["library_id"],
                        item.get("library_name"), item["emby_item_id"], item.get("tmdb_id"),
                        item["title"], item["kind"], item.get("category"), item.get("poster_url"),
                        item.get("overview"), item.get("production_year"),
                        item.get("runtime_minutes"), item.get("path"),
                        item.get("synced_at") or iso(),
                    ),
                )
            for item in episodes:
                self.conn.execute(
                    """INSERT INTO emby_episode_snapshot
                       (id, server_id, library_id, series_item_id, season_item_id,
                        emby_item_id, tmdb_id, season, episode, title, path,
                        synced_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.get("id") or str(uuid.uuid4()), server_id, item["library_id"],
                        item["series_item_id"], item.get("season_item_id"),
                        item["emby_item_id"], item.get("tmdb_id"), int(item["season"]),
                        int(item["episode"]), item.get("title"), item.get("path"),
                        item.get("synced_at") or iso(),
                    ),
                )

    def media(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM emby_media_snapshot ORDER BY title COLLATE NOCASE"
        ).fetchall()]

    def library_options(self) -> List[Dict[str, Any]]:
        """List snapshot libraries without contacting Emby."""
        rows = self.conn.execute(
            """SELECT server_id, library_id, COALESCE(library_name, library_id) AS library_name,
                      COUNT(*) AS item_count
                 FROM emby_media_snapshot
                GROUP BY server_id, library_id, library_name
                ORDER BY library_name COLLATE NOCASE, library_id"""
        ).fetchall()
        return [dict(row) for row in rows]

    def media_page(
        self,
        *,
        query: Optional[str] = None,
        kind: Optional[str] = None,
        library_id: Optional[str] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Return one SQL-aggregated, keyset-paginated Emby snapshot page."""
        clauses: List[str] = []
        params: List[Any] = []
        if query:
            clauses.append("media.title LIKE ?")
            params.append(f"%{query.strip()}%")
        if kind:
            clauses.append("media.kind = ?")
            params.append(kind)
        if library_id:
            clauses.append("media.library_id = ?")
            params.append(library_id)
        count_clauses = list(clauses)
        count_base_params = list(params)
        cursor_title, cursor_id = self._media_cursor(cursor)
        if cursor_title is not None and cursor_id:
            clauses.append(
                "(media.title COLLATE NOCASE > ? COLLATE NOCASE "
                "OR (media.title = ? COLLATE NOCASE AND media.id > ?))"
            )
            params.extend((cursor_title, cursor_title, cursor_id))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        count_where = (
            " WHERE " + " AND ".join(count_clauses)
            if count_clauses else ""
        )
        status_filter = ""
        status_params: List[Any] = []
        if status:
            accepted = {
                "missing": "partial",
                "complete": "complete",
                "partial": "partial",
                "current_complete": "current_complete",
                "ended": "ended",
                "in_library": "in_library",
            }
            expected_status = accepted.get(status, status)
            status_filter = " WHERE read_status = ?"
            status_params.append(expected_status)
        bounded = max(1, min(int(limit), 100))
        cte = f"""
            WITH present AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM emby_episode_snapshot
               WHERE tmdb_id IS NOT NULL GROUP BY tmdb_id
            ),
            tracked AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM subscription
               WHERE archived_at IS NULL AND enabled = 1 AND kind = 'tv'
               GROUP BY tmdb_id
            ),
            expected AS (
              SELECT episode.tmdb_id, COUNT(*) AS n
                FROM tmdb_episode_cache episode
               WHERE episode.aired = 1
                 AND EXISTS (
                   SELECT 1 FROM subscription sub
                    WHERE sub.tmdb_id = episode.tmdb_id
                      AND sub.kind = 'tv' AND sub.enabled = 1
                      AND sub.archived_at IS NULL
                      AND (sub.season IS NULL OR sub.season = episode.season)
                      AND episode.episode >= COALESCE(sub.start_episode, 1)
                 )
               GROUP BY episode.tmdb_id
            ),
            tmdb_latest_season AS (
              SELECT tmdb_id, MAX(season) AS season
                FROM tmdb_episode_cache
               WHERE aired = 1 AND season > 0
               GROUP BY tmdb_id
            ),
            tmdb_latest AS (
              SELECT episode.tmdb_id, episode.season, MAX(episode.episode) AS episode
                FROM tmdb_episode_cache episode
                JOIN tmdb_latest_season latest
                  ON latest.tmdb_id = episode.tmdb_id
                 AND latest.season = episode.season
               WHERE episode.aired = 1
               GROUP BY episode.tmdb_id, episode.season
            ),
            emby_latest_season AS (
              SELECT tmdb_id, MAX(season) AS season
                FROM emby_episode_snapshot
               WHERE tmdb_id IS NOT NULL AND season > 0
               GROUP BY tmdb_id
            ),
            emby_latest AS (
              SELECT episode.tmdb_id, episode.season, MAX(episode.episode) AS episode
                FROM emby_episode_snapshot episode
                JOIN emby_latest_season latest
                  ON latest.tmdb_id = episode.tmdb_id
                 AND latest.season = episode.season
               GROUP BY episode.tmdb_id, episode.season
            ),
            active AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM pipeline_task
               WHERE state NOT IN {FINISHED_STATE_SQL}
               GROUP BY tmdb_id
            ),
            base AS (
              SELECT media.*,
                     COALESCE(present.n, 0) AS present_episode_count,
                     COALESCE(expected.n, 0) AS expected_episode_count,
                     COALESCE(expected.n, 0) > 0 AS expected_episode_count_known,
                     MAX(COALESCE(expected.n, 0) - COALESCE(present.n, 0), 0)
                       AS missing_episode_count,
                     COALESCE(active.n, 0) AS active_task_count,
                     COALESCE(tracked.n, 0) > 0 AS subscription_tracked,
                     COALESCE(tmdb_latest.season, emby_latest.season)
                       AS latest_episode_season,
                     COALESCE(tmdb_latest.episode, emby_latest.episode)
                       AS latest_episode_number,
                     CASE
                       WHEN tmdb_latest.tmdb_id IS NOT NULL THEN 'tmdb'
                       WHEN emby_latest.tmdb_id IS NOT NULL THEN 'emby'
                       ELSE NULL
                     END AS latest_episode_source,
                     airing.status AS airing_status,
                     -- 一根轴，缺集优先，和 domain.library_status 同一套判定。
                     -- 没有订阅就数不出缺集，但播出状态照样分得出完结与追更中；
                     -- 两样都不知道时才是 in_library。
                     CASE
                       WHEN media.kind = 'movie' THEN 'complete'
                       WHEN COALESCE(tracked.n, 0) > 0
                        AND COALESCE(expected.n, 0) > COALESCE(present.n, 0)
                         THEN 'partial'
                       WHEN LOWER(TRIM(COALESCE(airing.status, '')))
                            IN {SERIES_ENDED_SQL} THEN 'ended'
                       WHEN COALESCE(tracked.n, 0) > 0
                        AND COALESCE(expected.n, 0) > 0 THEN 'current_complete'
                       WHEN airing.status IS NOT NULL
                        AND TRIM(airing.status) <> '' THEN 'current_complete'
                       ELSE 'in_library'
                     END AS read_status
                FROM emby_media_snapshot media
                LEFT JOIN present ON present.tmdb_id = media.tmdb_id
                LEFT JOIN tracked ON tracked.tmdb_id = media.tmdb_id
                LEFT JOIN expected ON expected.tmdb_id = media.tmdb_id
                LEFT JOIN tmdb_latest ON tmdb_latest.tmdb_id = media.tmdb_id
                LEFT JOIN emby_latest ON emby_latest.tmdb_id = media.tmdb_id
                LEFT JOIN active ON active.tmdb_id = media.tmdb_id
                LEFT JOIN tmdb_series_status airing
                  ON airing.tmdb_id = media.tmdb_id
                {where}
            )
        """
        rows = self.conn.execute(
            f"""{cte} SELECT * FROM base{status_filter}
                 ORDER BY title COLLATE NOCASE, id LIMIT ?""",
            (*params, *status_params, bounded + 1),
        ).fetchall()
        has_more = len(rows) > bounded
        rows = rows[:bounded]
        count = self.conn.execute(
            f"{cte.replace(where, count_where)} "
            f"SELECT COUNT(*) AS n FROM base{status_filter}",
            (*count_base_params, *status_params),
        ).fetchone()
        items = []
        for raw in rows:
            item = dict(raw)
            item.update({
                "status": item.pop("read_status"),
                "presentEpisodeCount": int(item.pop("present_episode_count")),
                "expectedEpisodeCount": int(item.pop("expected_episode_count")),
                "expectedEpisodeCountKnown": bool(item.pop("expected_episode_count_known")),
                "missingEpisodeCount": int(item.pop("missing_episode_count")),
                "activeTaskCount": int(item.pop("active_task_count")),
                "subscriptionTracked": bool(item.pop("subscription_tracked")),
                "airingStatus": item.pop("airing_status"),
                "latestEpisodeSeason": item.pop("latest_episode_season"),
                "latestEpisodeNumber": item.pop("latest_episode_number"),
                "latestEpisodeSource": item.pop("latest_episode_source"),
            })
            items.append(item)
        next_cursor = None
        if has_more and rows:
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {"title": rows[-1]["title"], "id": rows[-1]["id"]},
                    separators=(",", ":"),
                ).encode()
            ).decode().rstrip("=")
        return {
            "items": items,
            "total": int(count["n"]),
            "nextCursor": next_cursor,
            "syncedAt": self.latest_emby_sync(),
        }

    @staticmethod
    def _media_cursor(
        cursor: Optional[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        if not cursor:
            return None, None
        try:
            payload = json.loads(
                base64.urlsafe_b64decode(
                    cursor + "=" * (-len(cursor) % 4)
                ).decode()
            )
            return payload.get("title"), payload.get("id")
        except (ValueError, TypeError, json.JSONDecodeError):
            return None, None

    def media_by_tmdb(self, tmdb_id: int, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if kind:
            row = self.conn.execute(
                "SELECT * FROM emby_media_snapshot WHERE tmdb_id = ? AND kind = ? LIMIT 1",
                (int(tmdb_id), kind),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM emby_media_snapshot WHERE tmdb_id = ? LIMIT 1",
                (int(tmdb_id),),
            ).fetchone()
        return dict(row) if row else None

    def series_named_after_files(self, tmdb_ids: Sequence[int]) -> List[Dict[str, Any]]:
        """Series whose episodes Emby named after the file instead of the NFO.

        Emby names an episode from its filename when it creates the item before
        any sidecar exists, and it never revisits that name on its own: a plain
        refresh only fills in what is *missing*, and the name is not missing.
        An episode title that is character-for-character the file's own stem is
        that and nothing else -- a real episode name never spells out its own
        release tags -- so it is a safe signal to aim a forced refresh at.
        """
        if not tmdb_ids:
            return []
        marks = ",".join("?" for _ in tmdb_ids)
        rows = self.conn.execute(
            f"""SELECT DISTINCT server_id, series_item_id, tmdb_id, title, path
                  FROM emby_episode_snapshot
                 WHERE tmdb_id IN ({marks}) AND title IS NOT NULL AND path IS NOT NULL""",
            [int(value) for value in tmdb_ids],
        ).fetchall()
        found: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in rows:
            stem = PurePosixPath(str(row["path"])).stem
            if not stem or row["title"] != stem:
                continue
            found.setdefault((row["server_id"], row["series_item_id"]), {
                "server_id": row["server_id"],
                "item_id": row["series_item_id"],
                "tmdb_id": row["tmdb_id"],
            })
        return list(found.values())

    def latest_emby_sync(self) -> Optional[str]:
        row = self.conn.execute(
            "SELECT MAX(synced_at) AS synced_at FROM emby_media_snapshot"
        ).fetchone()
        return row["synced_at"] if row and row["synced_at"] else None

    def media_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM emby_media_snapshot WHERE id = ? OR emby_item_id = ? LIMIT 1",
            (item_id, item_id),
        ).fetchone()
        return dict(row) if row else None

    def present_episodes(self, tmdb_id: int) -> Set[Tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT season, episode FROM emby_episode_snapshot WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchall()
        return {(int(row["season"]), int(row["episode"])) for row in rows}

    def episodes_for_item(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        if item.get("tmdb_id"):
            rows = self.conn.execute(
                """SELECT * FROM emby_episode_snapshot WHERE tmdb_id = ?
                   ORDER BY season, episode""",
                (item["tmdb_id"],),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT * FROM emby_episode_snapshot WHERE series_item_id = ?
                   ORDER BY season, episode""",
                (item["emby_item_id"],),
            ).fetchall()
        return [dict(row) for row in rows]

    def replace_tmdb_episodes(self, tmdb_id: int, episodes: Sequence[Dict[str, Any]]) -> None:
        seasons = sorted({int(item["season"]) for item in episodes})
        with self.conn:
            for season in seasons:
                self.conn.execute(
                    "DELETE FROM tmdb_episode_cache WHERE tmdb_id = ? AND season = ?",
                    (int(tmdb_id), season),
                )
            for episode in episodes:
                self.conn.execute(
                    """INSERT INTO tmdb_episode_cache
                       (tmdb_id, season, episode, title, air_date, aired, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        int(tmdb_id), int(episode["season"]), int(episode["episode"]),
                        episode.get("title"), episode.get("air_date"),
                        int(bool(episode.get("aired"))), episode.get("fetched_at") or iso(),
                    ),
                )

    def aired_episodes(self, tmdb_id: int) -> Set[Tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT season, episode FROM tmdb_episode_cache WHERE tmdb_id = ? AND aired = 1",
            (int(tmdb_id),),
        ).fetchall()
        return {(int(row["season"]), int(row["episode"])) for row in rows}

    def latest_episode(self, tmdb_id: int) -> Optional[Dict[str, Any]]:
        """Return the latest normal-season episode from cached local snapshots.

        TMDB describes the external airing state.  Emby is used only when that
        local TMDB cache has no aired normal-season episode; neither branch
        performs an external request.
        """
        for table, source, where in (
            ("tmdb_episode_cache", "tmdb", "aired = 1"),
            ("emby_episode_snapshot", "emby", "1 = 1"),
        ):
            row = self.conn.execute(
                f"""SELECT season, episode FROM {table}
                    WHERE tmdb_id = ? AND season > 0 AND {where}
                    ORDER BY season DESC, episode DESC LIMIT 1""",
                (int(tmdb_id),),
            ).fetchone()
            if row:
                return {
                    "season": int(row["season"]),
                    "episode": int(row["episode"]),
                    "source": source,
                }
        return None

    def cached_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(
            """SELECT season, episode, title, air_date, aired, fetched_at
               FROM tmdb_episode_cache WHERE tmdb_id = ?
               ORDER BY season, episode""",
            (int(tmdb_id),),
        ).fetchall()]

    def tmdb_cache_fetched_at(self, tmdb_id: int) -> Optional[datetime]:
        row = self.conn.execute(
            "SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def tmdb_episodes_fetched_at(
        self, tmdb_id: int, season: Optional[int] = None,
    ) -> Optional[datetime]:
        """The oldest cache timestamp behind this show's aired-episode list.

        The oldest rather than the newest: the aired set is only as trustworthy
        as its stalest season, and a caller deciding it has everything needs to
        know how old the worst part of that answer is.
        """
        sql = "SELECT MIN(fetched_at) AS fetched_at FROM tmdb_episode_cache WHERE tmdb_id = ?"
        params: List[Any] = [int(tmdb_id)]
        if season is not None:
            sql += " AND season = ?"
            params.append(int(season))
        row = self.conn.execute(sql, params).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def tmdb_season_fetched_at(self, tmdb_id: int, season: int) -> Optional[datetime]:
        row = self.conn.execute(
            """SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache
               WHERE tmdb_id = ? AND season = ?""",
            (int(tmdb_id), int(season)),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def record_series_status(self, tmdb_id: int, status: Optional[str]) -> None:
        """记下 TMDB 对这部剧的播出状态原文，取不到就记 NULL。

        取不到也要落一行：``fetched_at`` 是刷新节流的依据，不写的话一部 TMDB 上
        查不到的剧会在每一轮刷新里重新去问一遍。
        """
        with self.conn:
            self.conn.execute(
                """INSERT INTO tmdb_series_status (tmdb_id, status, fetched_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(tmdb_id) DO UPDATE SET
                     status = excluded.status,
                     fetched_at = excluded.fetched_at""",
                ((int(tmdb_id)), (status or None), iso()),
            )

    def series_status(self, tmdb_id: Optional[int]) -> Optional[str]:
        if tmdb_id is None:
            return None
        row = self.conn.execute(
            "SELECT status FROM tmdb_series_status WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchone()
        return row["status"] if row and row["status"] else None

    def series_status_refresh_targets(self, max_age: timedelta) -> List[Dict[str, Any]]:
        """媒体库里该重新问一次播出状态的剧集。

        以 Emby 快照为准而不是订阅表：未订阅的剧同样要分出完结与追更中，它们才是
        货架上的大多数。同一部剧在多个库里各有一条快照，按 tmdb_id 归一次。
        """
        cutoff = iso(utcnow() - max_age)
        rows = self.conn.execute(
            """SELECT media.tmdb_id AS tmdb_id, MIN(media.title) AS title
                 FROM emby_media_snapshot media
                 LEFT JOIN tmdb_series_status cached
                   ON cached.tmdb_id = media.tmdb_id
                WHERE media.kind = 'tv' AND media.tmdb_id IS NOT NULL
                  AND (cached.fetched_at IS NULL OR cached.fetched_at < ?)
                GROUP BY media.tmdb_id
                ORDER BY MIN(media.title) COLLATE NOCASE""",
            (cutoff,),
        ).fetchall()
        return [{"tmdbId": int(row["tmdb_id"]), "title": row["title"]} for row in rows]

    def mappings(self, server_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if server_id:
            rows = self.conn.execute(
                "SELECT * FROM media_library_mapping WHERE server_id = ? ORDER BY category",
                (server_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM media_library_mapping ORDER BY server_id, category").fetchall()
        return [dict(row) for row in rows]

    def upsert_mapping(self, mapping: Dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO media_library_mapping
                   (server_id, category, library_id, library_name, local_root)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(server_id, category) DO UPDATE SET
                     library_id = excluded.library_id,
                     library_name = excluded.library_name,
                     local_root = excluded.local_root""",
                (
                    mapping["server_id"], mapping["category"], mapping["library_id"],
                    mapping["library_name"], mapping.get("local_root", "/media"),
                ),
            )

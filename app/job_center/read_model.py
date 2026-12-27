"""Read model that shapes job, media and resource rows for the console."""

import base64
import json
import sqlite3
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional

from app.pipeline_store import PipelineStore, iso, utcnow
from app.domain import normalize_share_url
from app.application.subscription_attention import WATCH_REASON_SQL
from app.pipeline_store.selection_capability import blocked_source_ids, selection_snapshot
from app.pipeline_store.resource_waits import actionable_numbering_task_ids, latest_task_event_sql

from .operations import OPERATIONS, Operation
from .constants import (
    ACTIVE_STATES,
    DISMISSIBLE_FAILURE_SQL,
    CURRENT_DEMAND_SQL,
    TRANSFER_REVIEW_SQL,
    FUNCTIONS,
    FUNCTION_LABELS,
    JOB_HISTORY_VISIBLE_SQL,
    MEDIA_STATE_ALIASES,
    MODULES,
    PIPELINE_FUNCTION_SQL,
    PIPELINE_STATE_SQL,
    PIPELINE_VISIBLE_SQL,
    STATE_ORDER,
    TERMINAL_STATES,
    _safe,
    is_resolved_job_history,
)
from .media_projection import MediaJobProjection
from .page_query import JobAttention, JobDisposition
from .store import JobStore


_MEDIA_EVENT_FIELDS_SQL = f"""
CASE WHEN task.state='cancelled' THEN (
    {latest_task_event_sql('task.id', 'event.stage')}
) END AS last_event_stage,
task.id IN (SELECT value FROM json_each(?)) AS source_numbering_wait,
({WATCH_REASON_SQL}) AS watch_reason,
CASE WHEN task.state NOT IN ('failed','awaiting_selection','waiting_resource') AND task.delivery_hold_reason IS NULL
     THEN 1 WHEN task.subscription_id IS NULL THEN 1 ELSE ({CURRENT_DEMAND_SQL}) END AS current_demand
"""
# Resource-numbering authorization queries intentionally project only raw state
# and source_numbering_wait. Never make them depend on display-only watch columns.
_MEDIA_JOB_STATE_SQL = f"CASE WHEN source_numbering_wait THEN 'waiting_user' ELSE {PIPELINE_STATE_SQL} END"
_MEDIA_LIST_STATE_SQL = f"CASE WHEN source_numbering_wait THEN 'waiting_user' WHEN current_demand AND watch_reason='no_selectable_source' THEN 'waiting_resource' ELSE {PIPELINE_STATE_SQL} END"

# Keep the three filter options aligned with the console's recovery links.
_ATTENTION_SQL = f"""
CASE
  WHEN source_numbering_wait THEN 'episode_mapping'
  WHEN state_group='waiting_user' AND delivery_hold_reason='delivery_binding_changed'
       AND state='transferring' AND failure_code='file_not_matched'
       AND delivery_reservation_id IS NOT NULL AND transfer_job_id IS NOT NULL THEN 'original_transfer'
  WHEN state_group='waiting_user' AND delivery_hold_reason IN (
      'identity_original_transfer_review', 'identity_mapping_changed', 'resource_evidence_changed',
      'original_transfer_failed', 'original_file_content_changed'
  ) THEN 'original_transfer'
  WHEN state_group='waiting_user' AND subscription_id IS NOT NULL AND episode>0
      AND delivery_hold_reason IN (
          'identity_coordinates_review', 'identity_candidate_source_changed', 'identity_candidate_not_resolved',
          'original_file_target_unconfirmed', 'original_file_interpretation_withdrawn', 'original_file_mapping_changed'
      ) THEN 'episode_mapping'
  WHEN state_group='failed' THEN CASE
      WHEN {TRANSFER_REVIEW_SQL} THEN 'original_transfer'
      WHEN failure_code IN (
          'identity_original_transfer_review', 'identity_mapping_changed', 'resource_evidence_changed',
          'original_transfer_failed', 'original_file_content_changed'
      ) THEN 'original_transfer'
      WHEN subscription_id IS NOT NULL THEN CASE
          WHEN episode>0 AND failure_code='season_unknown' THEN 'episode_mapping'
          WHEN failure_code IN ('transfer_timeout','identity_prior_acquisition_requires_reconciliation') THEN 'original_transfer'
          WHEN failure_code IN ('file_not_matched', 'file_identity_unconfirmed', 'file_target_conflict') THEN 'original_file'
      END
  END
END
"""


# A failed task needs a person only when a supported next step exists. A
# completed receive being checked by the scheduler does not ask for a second action.
_HUMAN_MEDIA_SQL = f"""(current_demand AND watch_reason IS NULL AND episode_hold_reason IS NULL AND (
    state_group='waiting_user' OR (
        state_group='failed' AND (
            ({_ATTENTION_SQL}) IS NOT NULL OR
            (COALESCE(retryable,0)=1 AND substr(COALESCE(completion_policy,''),1,7)<>'legacy_')
        ) AND NOT EXISTS (
            SELECT 1 FROM job_run j
             WHERE j.kind='episode_gap_review' AND j.target_id=mapped_task.transfer_job_id
               AND j.state IN ('queued','running','waiting_retry')
               AND mapped_task.failure_code IN ('file_not_matched','file_identity_unconfirmed','file_target_conflict')
               AND mapped_task.delivery_hold_reason IS NULL AND mapped_task.episode_hold_reason IS NULL
        )
    )
))"""
_HISTORY_MEDIA_SQL = f"""(
    (state_group IN ('completed','adopted','succeeded','cancelled','failed')
     OR (state_group='waiting_user' AND NOT current_demand))
    AND NOT (current_demand AND watch_reason IS NOT NULL)
    AND NOT {_HUMAN_MEDIA_SQL}
)"""
_HUMAN_JOB_SQL = """(state='waiting_user' OR (
    state='failed' AND source='manual' AND retired_at IS NULL
    AND kind NOT IN ('emby_sync','presentation_observe','episode_gap_search','episode_gap_review')
))"""


class JobReadModel:
    def __init__(
        self, conn: sqlite3.Connection, store: JobStore, *,
        tasks: PipelineStore | None = None,
        manual_pack_gaps: Callable[[str], list[dict]] | None = None,
        automatic_search: Callable[[], bool] = lambda: True,
    ):
        self.conn, self.store = conn, store
        self.tasks = tasks if tasks is not None else PipelineStore(conn)
        if store.conn is not conn or self.tasks.conn is not conn:
            raise ValueError('job_read_connection_mismatch')
        self.manual_pack_gaps = manual_pack_gaps
        self.media = MediaJobProjection(conn, self.tasks, automatic_search=automatic_search)

    @staticmethod
    def _job_function(module: str) -> str:
        return {
            "resources": "search",
            "sync": "sync",
            "system": "system",
        }.get(module, "system")

    @staticmethod
    def _function_label(function: str) -> str:
        return FUNCTION_LABELS.get(function, function)

    def pipeline_function(self, task: Dict[str, Any]) -> str:
        return self.media.function(task)

    def pipeline_function_label(self, task: Dict[str, Any]) -> str:
        return self._function_label(self.media.function(task))

    # 界面按状态分四段展示（需要处理 / 进行中 / 等待中 / 已完成），所以计数必须
    # 把终态也算进来——只统计活跃状态会让「已完成」永远是 0，而列表里明明躺着
    # 几十条已完成的记录。
    STATE_KEYS = (
        "queued", "running", "waitingUser", "waitingResource",
        "waitingRetry", "failed", "succeeded", "cancelled",
    )
    STATE_KEY_ALIASES = {
        "waiting_user": "waitingUser",
        "waiting_resource": "waitingResource",
        "waiting_retry": "waitingRetry",
        # 媒体任务的「已完成」有两种写法：自己跑完的和被别处接管的。
        "completed": "succeeded",
        "adopted": "succeeded",
    }

    def summary(self) -> Dict[str, Any]:
        with selection_snapshot(self.conn):
            return self._summary_snapshot()

    def _summary_snapshot(self) -> Dict[str, Any]:
        result = {
            module: dict.fromkeys(self.STATE_KEYS, 0) for module in MODULES
        }
        functions = {
            function: dict.fromkeys(self.STATE_KEYS, 0) for function in FUNCTIONS
        }
        watch = dict.fromkeys(FUNCTIONS, 0)
        human = dict.fromkeys(FUNCTIONS, 0)
        history = dict.fromkeys(FUNCTIONS, 0)
        # Most dashboard polls have ordinary jobs but no choice/numbering work.
        # Two indexed EXISTS seeks in one read avoid opening either evidence
        # projection when its state is absent. The surrounding read snapshot
        # prevents a concurrent task transition from invalidating this shortcut.
        needs_numbering, needs_choices = self.conn.execute("""
            SELECT EXISTS(SELECT 1 FROM pipeline_task WHERE state='waiting_resource'),
                   EXISTS(SELECT 1 FROM pipeline_task WHERE state='awaiting_selection')
        """).fetchone()
        numbering_ids = json.dumps(sorted(actionable_numbering_task_ids(self.conn))) if needs_numbering else "[]"
        blocked_ids = blocked_source_ids(self.conn) if needs_choices else "[]"
        pipeline_rows = self.conn.execute(
            f"""WITH base AS (
                    SELECT task.*, {_MEDIA_EVENT_FIELDS_SQL}, ({DISMISSIBLE_FAILURE_SQL}) AS dismissible
                      FROM pipeline_task task
                     WHERE {PIPELINE_VISIBLE_SQL}
                ), mapped AS (
                    SELECT base.*,
                           {_MEDIA_LIST_STATE_SQL} AS state_group,
                           {PIPELINE_FUNCTION_SQL} AS function_group
                      FROM base
                )
                SELECT state_group, function_group, COUNT(*) AS n,
                       SUM(state IN ('adopted','cancelled','completed')
                           AND COALESCE(completed_at, updated_at) <= ?) AS clearable_count,
                       SUM(current_demand AND watch_reason IN ('record','incomplete_history')) AS watch_count,
                       SUM(state_group IN ('waiting_user','failed') AND current_demand AND watch_reason IN ('record','incomplete_history')) AS watch_attention,
                       SUM(dismissible) AS failed_count, SUM({_HUMAN_MEDIA_SQL}) AS human_count,
                       SUM({_HISTORY_MEDIA_SQL}) AS history_count
                  FROM mapped mapped_task
                 GROUP BY state_group, function_group""",
            (numbering_ids, blocked_ids, iso()),
        ).fetchall()
        clearable_failed = 0
        clearable_media = 0
        watch_attention = 0
        for row in pipeline_rows:
            watch_attention += int(row["watch_attention"] or 0)
            clearable_media += int(row["clearable_count"] or 0)
            clearable_failed += int(row["failed_count"])
            watch[row["function_group"]] += int(row["watch_count"] or 0)
            human[row["function_group"]] += int(row["human_count"] or 0)
            history[row["function_group"]] += int(row["history_count"] or 0)
            key = self.STATE_KEY_ALIASES.get(
                row["state_group"], row["state_group"]
            )
            if key in result["media"]:
                result["media"][key] += int(row["n"])
            if key in functions[row["function_group"]]:
                functions[row["function_group"]][key] += int(row["n"])

        job_rows = self.conn.execute(
            f"""SELECT module, state, COUNT(*) AS n,
                      SUM({JOB_HISTORY_VISIBLE_SQL}) AS visible_count,
                      SUM(({JOB_HISTORY_VISIBLE_SQL}) AND {_HUMAN_JOB_SQL}) AS human_count,
                      SUM(({JOB_HISTORY_VISIBLE_SQL}) AND state IN ('succeeded','cancelled','failed')
                          AND NOT {_HUMAN_JOB_SQL}) AS history_count,
                      MIN(COALESCE(next_run_at, created_at)) AS due
                 FROM job_run
                WHERE ({JOB_HISTORY_VISIBLE_SQL})
                   OR state IN ('queued','waiting_retry','running')
                GROUP BY module, state"""
        ).fetchall()
        # Counts, clearable history and queue ages share one grouped read.
        # Hidden active jobs still contribute to the queue, as before, while
        # hidden history must never reappear in visible or clearable counts.
        clearable_jobs = 0
        for row in job_rows:
            visible = int(row["visible_count"])
            if row["state"] in {"succeeded", "cancelled"}:
                clearable_jobs += visible
            elif row["state"] == "failed":
                clearable_failed += visible
            if row["module"] not in result:
                continue
            key = self.STATE_KEY_ALIASES.get(row["state"], row["state"])
            if key in result[row["module"]]:
                result[row["module"]][key] += visible
            function = self._job_function(row["module"])
            human[function] += int(row["human_count"] or 0)
            history[function] += int(row["history_count"] or 0)
            if key in functions[function]:
                functions[function][key] += visible
        return {
            "modules": result,
            "functions": functions,
            "humanFunctions": human,
            "watchFunctions": watch,
            "historyFunctions": history,
            "queue": self._queue_summary_rows(job_rows),
            "attentionCount": sum(
                values["waitingUser"] + values["failed"]
                for values in result.values()
            ) - watch_attention,
            "clearableCount": clearable_jobs + clearable_media,
            "clearableFailedCount": clearable_failed,
        }

    def queue_summary(self) -> Dict[str, Any]:
        # 等待时间要从「本该开始跑的时刻」算起，不是从作业被创建那一刻。
        # 带退避的作业创建于半天前却约在一小时后重试，按创建时间算就会报出
        # 「已等待 13 小时」——它其实一分钟都没有被耽误。
        rows = self.conn.execute(
            """SELECT module, state, COUNT(*) AS n,
                      MIN(COALESCE(next_run_at, created_at)) AS due
                 FROM job_run
                WHERE state IN ('queued','waiting_retry','running')
                GROUP BY module, state"""
        ).fetchall()
        return self._queue_summary_rows(rows)

    def _queue_summary_rows(self, rows: Iterable[sqlite3.Row]) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            function: {"queued": 0, "running": 0, "oldestWaitSeconds": 0}
            for function in FUNCTIONS
        }
        due: Dict[str, str] = {}
        for row in rows:
            if row["state"] not in {"queued", "waiting_retry", "running"}:
                continue
            function = self._job_function(str(row["module"] or "system"))
            bucket = summary[function]
            if row["state"] == "running":
                bucket["running"] += int(row["n"])
                continue
            bucket["queued"] += int(row["n"])
            if row["due"] and (function not in due or row["due"] < due[function]):
                due[function] = row["due"]
        for function, oldest in due.items():
            try:
                summary[function]["oldestWaitSeconds"] = max(
                    0, int((utcnow() - datetime.fromisoformat(oldest)).total_seconds())
                )
            except ValueError:
                pass
        return summary

    def operations(self) -> List[Dict[str, Any]]:
        """目录表里每一条作业的运行态：定时设置、正在跑的那次、上一次跑完的那次。

        「上次执行」从 job_run 回查，不读 automation_schedule.last_run_at——
        后者只有 4 条定时计划有，而且只记时刻，答不出「跑成没跑成」。从
        job_run 查得到状态与失败原因，一条路径覆盖全部 12 条。

        代价是 job_run 会按 30 天清理成功记录（``JobStore.prune``），所以
        更久以前跑过的会显示成没跑过。对一张维护页来说，「30 天内没跑过」
        本来就是要看的那个信号。
        """
        schedules = {
            row["id"]: dict(row)
            for row in self.conn.execute("SELECT * FROM automation_schedule")
        }
        items: List[Dict[str, Any]] = []
        for operation in OPERATIONS:
            schedule = schedules.get(operation.id, {})
            item: Dict[str, Any] = {
                "id": operation.id,
                "group": operation.group,
                "schedulable": operation.schedulable,
                "danger": operation.danger,
                "requires": operation.requires,
                "cron": schedule.get("cron") if operation.schedulable else None,
                "enabled": (
                    bool(schedule.get("enabled")) if operation.schedulable else None
                ),
                "nextRunAt": schedule.get("next_run_at") if operation.schedulable else None,
                "active": self._operation_run(operation, active=True),
                "lastRun": self._operation_run(operation, active=False),
            }
            items.append(item)
        return items

    def _operation_run(
        self, operation: Operation, *, active: bool,
    ) -> Optional[Dict[str, Any]]:
        # 被取消的那次也算「上一次执行」——人确实动过它，页面上要看得见。
        states = ACTIVE_STATES if active else TERMINAL_STATES
        clauses = ["kind = ?", "history_hidden_at IS NULL"]
        params: List[Any] = [operation.kind]
        if operation.mode is not None:
            clauses.append("mode = ?")
            params.append(operation.mode)
        elif operation.kind == "temp_organize":
            clauses.append("mode IS NULL")
        if operation.target_id is not None:
            clauses.append("target_id = ?")
            params.append(operation.target_id)
        placeholders = ",".join("?" for _ in states)
        params.extend(sorted(states))
        row = self.conn.execute(
            f"""SELECT id, state, source, created_at, started_at, completed_at,
                       failure_code, failure_detail
                  FROM job_run
                 WHERE {' AND '.join(clauses)} AND state IN ({placeholders})
                 ORDER BY created_at DESC LIMIT 1""",
            tuple(params),
        ).fetchone()
        if not row:
            return None
        return {
            "jobId": row["id"],
            "state": row["state"],
            "source": row["source"],
            "createdAt": row["created_at"],
            "startedAt": row["started_at"],
            "completedAt": row["completed_at"],
            "failureCode": row["failure_code"],
            "failureDetail": row["failure_detail"],
        }

    # 铃铛只认落了盘的失败——job_run 与 pipeline_task。运行日志是内存里的
    # 一个 deque，进程重启就空了；让铃铛去数它，重启后「3 条未读」当场变成
    # 0 条，这个数字被推翻一次，之后就没人再信它。
    def notifications(self, limit: int = 20) -> Dict[str, Any]:
        """失败的作业与任务，配一条「读到哪儿了」的水位线。"""
        bounded = max(1, min(int(limit), 100))
        state = self.conn.execute(
            "SELECT read_before, cleared_before FROM notification_read_state WHERE id = 1"
        ).fetchone()
        read_before = state["read_before"] if state else None
        cleared_before = state["cleared_before"] if state else None
        cutoff = self._timestamp(read_before)
        items = self.list(states=["failed"], limit=bounded, updated_after=cleared_before)["items"]
        for item in items:
            item["unread"] = self._timestamp(item.get("updatedAt")) > cutoff
        return {
            "unread": self._unread_count(read_before),
            "readBefore": read_before,
            "items": items,
        }

    def _unread_count(self, read_before: Optional[str]) -> int:
        # 数的是整张表，不是上面截断过的那 20 条。清单只给最近的一屏，未读数
        # 不能跟着截断——否则第 21 条失败发生时，铃铛上的数字一动不动。
        watermark = read_before or ""
        return int(self.conn.execute(
            f"""SELECT (
                   SELECT COUNT(*) FROM job_run
                    WHERE state='failed' AND ({JOB_HISTORY_VISIBLE_SQL}) AND updated_at > ?
                 ) + (
                   SELECT COUNT(*) FROM pipeline_task task
                    WHERE task.state='failed' AND task.updated_at > ? AND {PIPELINE_VISIBLE_SQL}
                 )""",
            (watermark, watermark),
        ).fetchone()[0])

    def list(
        self,
        module: Optional[str] = None,
        function: Optional[str] = None,
        state: Optional[str] = None,
        source: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 100,
        states: Optional[Iterable[str]] = None,
        *,
        updated_after: str | None = None,
        attention: JobAttention | None = None,
        disposition: JobDisposition | None = None,
    ) -> Dict[str, Any]:
        bounded_limit = max(1, min(int(limit), 200))
        if function and function not in FUNCTIONS:
            raise ValueError("功能无效")
        selected = [state] if state else [item for item in (states or []) if item]
        cursor_rank, cursor_updated, cursor_id = self._decode_cursor(cursor)
        items: List[Dict[str, Any]] = []
        media_functions = {"search", "transfer", "organize", "strm", "delivery"}
        include_media = (
            source in {None, "subscription"}
            and module in {None, "media"}
            and (function is None or function in media_functions)
        )
        if include_media:
            rank_sql = self._state_rank_sql("state_group")
            filters: List[str] = []
            values: List[Any] = []
            if selected:
                # 媒体任务的终态在库里写作 completed / adopted，界面上都叫「已完成」。
                expanded = sorted({
                    name
                    for item in selected
                    for name in MEDIA_STATE_ALIASES.get(item, (item,))
                })
                state_clause = f"state_group IN ({','.join('?' for _ in expanded)})"
                if (
                    disposition == "history"
                    and {"succeeded", "cancelled", "failed"}.issubset(set(selected))
                ):
                    state_clause = f"({state_clause} OR (state_group='waiting_user' AND NOT current_demand))"
                filters.append(state_clause)
                values.extend(expanded)
            if function:
                filters.append("function_group = ?")
                values.append(function)
            if attention:
                filters.append(f"({_ATTENTION_SQL}) = ?")
                values.append(attention)
            if disposition:
                watch = "(current_demand AND COALESCE(watch_reason,'') IN ('record','incomplete_history'))"
                filters.append({"human": _HUMAN_MEDIA_SQL, "watch": watch,
                                "history": _HISTORY_MEDIA_SQL}[disposition])
            if updated_after:
                filters.append("updated_at > ?")
                values.append(updated_after)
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
            # Terminal-only feeds (including notifications) cannot contain numbering waits.
            numbering = actionable_numbering_task_ids(self.conn) if (
                not selected or {"waiting_resource", "waiting_user"}.intersection(selected)
            ) else set()
            rows = self.conn.execute(
                f"""WITH base AS (
                      SELECT {", ".join("task." + name for name in MediaJobProjection.LIST_COLUMNS)},
                             {_MEDIA_EVENT_FIELDS_SQL}
                        FROM pipeline_task task
                       WHERE {PIPELINE_VISIBLE_SQL}
                    ), mapped AS (
                      SELECT base.*,
                             {_MEDIA_LIST_STATE_SQL} AS state_group,
                             {PIPELINE_FUNCTION_SQL} AS function_group
                        FROM base
                    ),
                    ranked AS (
                      SELECT *, {rank_sql} AS state_rank FROM mapped
                    )
                    SELECT * FROM ranked mapped_task{where}
                    ORDER BY state_rank, updated_at DESC, id
                    LIMIT ?""",
                (json.dumps(sorted(numbering)), blocked_source_ids(self.conn) if not selected or {"waiting_user", "waiting_resource"}.intersection(selected) else "[]", *values, bounded_limit + 1),
            ).fetchall()
            items.extend(self.media.items([dict(row) for row in rows]))

        include_jobs = False
        job_function: Optional[str] = None
        if function:
            include_jobs = function in {"search", "sync", "system"} and module != "media"
            job_function = function
        else:
            include_jobs = module != "media"
        if include_jobs and attention is None and disposition != "watch":
            clauses: List[str] = [JOB_HISTORY_VISIBLE_SQL]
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
            if disposition:
                clauses.append(
                    _HUMAN_JOB_SQL
                    if disposition == "human"
                    else f"(state IN ('succeeded','cancelled','failed') AND NOT {_HUMAN_JOB_SQL})"
                )
            if selected:
                clauses.append(
                    f"state IN ({','.join('?' for _ in selected)})"
                )
                params.extend(selected)
            if source:
                clauses.append("source = ?")
                params.append(source)
            if updated_after:
                clauses.append("updated_at > ?")
                params.append(updated_after)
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
                item["id"],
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
            "WHEN 'waiting_retry' THEN 4 WHEN 'waiting_resource' THEN 5 "
            "WHEN 'succeeded' THEN 6 "
            "WHEN 'completed' THEN 6 WHEN 'adopted' THEN 6 "
            "WHEN 'cancelled' THEN 7 ELSE 99 END"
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
            return self.media.detail(job_id.removeprefix("media:"))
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
        # A later completed *same-scope scheduled operation* contextualizes
        # the old failure; it never changes that record or proves media delivery.
        operation = next((op for op in OPERATIONS if op.schedulable and not op.danger
                          and (job["kind"], job["mode"], job["target_id"]) == (op.kind, op.mode, op.target_id)), None)
        if operation and job["state"] == "failed" and job.get("completed_at"):
            upcoming = self.conn.execute("SELECT next_run_at FROM automation_schedule WHERE id=? AND enabled=1",
                                         (operation.id,)).fetchone()
            if upcoming and upcoming["next_run_at"]:
                item["nextOperationAt"] = upcoming["next_run_at"]
            latest = self.conn.execute("""
                SELECT id, state, completed_at FROM job_run
                 WHERE dedupe_key=? AND module=? AND kind=? AND target_type IS ?
                   AND target_id IS ? AND mode IS ? AND created_at > ?
                   AND retired_at IS NULL AND history_hidden_at IS NULL
                 ORDER BY created_at DESC, id DESC LIMIT 1
            """, (job["dedupe_key"], job["module"], job["kind"], job["target_type"],
                  job["target_id"], job["mode"], job["completed_at"])).fetchone()
            if latest and latest["state"] == "succeeded" and latest["completed_at"]:
                item["laterSuccess"] = {"jobId": "job:" + latest["id"], "completedAt": latest["completed_at"]}
                item["canRetry"] = False
        relations = self.store.relations(job["id"])
        children: list[dict] = []
        related: list[dict] = []
        for relation in relations:
            if relation["item_type"] == "gap_request":
                continue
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

    def pack_scan(self, job_id: str, subscription_id: str) -> Dict[str, Any]:
        """What the pack-scan dialog is waiting on: progress, then the table.

        The scan's answer lives in the job's own metadata until someone
        confirms it, so it is read from there rather than from any resource
        record -- a hand-pasted link never becomes one.
        """

        job = self.store.get(job_id.removeprefix("job:"))
        if job["kind"] != "share_cherry_pick" or job["target_id"] != subscription_id:
            raise KeyError(job_id)
        item = self._job_item(job)
        events = self.store.events(job["id"])
        # 这里不回 jobId：调用方在地址里刚写过它，而前端的 api() 一见到 jobId 就把
        # 作业塞进任务浮窗并刷新整个任务中心——每两秒一次的轮询不该带上这个副作用。
        return {
            "state": job["state"],
            "progress": item["progress"],
            # 扫描过程中界面只有这一行字可看，它就是最后一条进度事件。
            "detail": _safe(events[-1]["detail"]) if events else None,
            "error": item["error"],
            "preview": self._open_preview(
                json.loads(job["metadata_json"] or "{}").get("preview"),
                subscription_id,
            ),
        }

    def _open_preview(
        self, preview: Optional[Dict[str, Any]], subscription_id: str,
    ) -> Optional[Dict[str, Any]]:
        """The scan's table, minus the episodes that stopped waiting.

        A scan is a photograph of the share taken once; the gaps move on
        without it.  Confirm five of twelve episodes and come back to the same
        scan and the five landed ones are still sitting there, checked -- and
        confirming again only earns a「这一集已经不在等待资源」from
        ``commit_manual_pack``, which is the right refusal delivered far too
        late to help.  Intersecting with the gaps as they are right now is also
        what makes a scan resumable at all: what is left of it is exactly what
        is still worth picking.
        """

        if not preview:
            return preview
        if self.manual_pack_gaps is None:
            raise ValueError("补集核对服务不可用")
        gaps = self.manual_pack_gaps(subscription_id)
        open_task_ids = {gap["taskId"] for gap in gaps}
        rows = [
            row for row in (preview.get("rows") or [])
            if row.get("taskId") in open_task_ids
        ]
        return {
            **preview,
            "rows": rows,
            "wantedCount": len(gaps),
            "matchedCount": sum(1 for row in rows if row.get("status") == "matched"),
            "seasonUnknownCount": sum(
                1 for row in rows if row.get("status") == "season_unknown"
            ),
        }

    def resumable_pack_scan(self, subscription_id: str) -> Optional[Dict[str, Any]]:
        """The scan this subscription could pick up again, if there is one.
        """

        for job in self.store.recent_for_target("share_cherry_pick", subscription_id):
            if job["state"] in {"failed", "cancelled"}:
                continue
            preview = self._open_preview(
                json.loads(job["metadata_json"] or "{}").get("preview"),
                subscription_id,
            )
            pickable = [row for row in (preview or {}).get("rows") or [] if row["options"]]
            # 还在跑的扫描没有 preview 可数，但它正是最该接回去的那一个。
            if job["state"] in {"queued", "running"} or pickable:
                return {
                    "jobId": job["id"],
                    "state": job["state"],
                    "remainingCount": len(pickable),
                    # 展示用，所以给不带访问码的那一版。
                    "url": normalize_share_url(str((preview or {}).get("url") or "")),
                }
        return None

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
                if job_id.startswith("job:"):
                    row = self.store.get(job_id.removeprefix("job:"))
                    if row.get("retired_at") or is_resolved_job_history(self.conn, row):
                        missing.append(job_id)
                    else:
                        items.append(self._job_item(row))
                    continue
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
            **({"subscriptionId": row["target_id"]} if row["kind"] == "subscription_reconcile"
               and row.get("target_type") == "subscription" and row.get("target_id") not in {None, "all"} else {}),
            "canRetry": row["state"] == "failed" and not row.get("retired_at")
            and not is_resolved_job_history(self.conn, row) and row["kind"] not in {"emby_sync", "presentation_observe", "temp_import_run"},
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
                {"code": row.get("error_code"), "message": "资源查询失败或被限流"}
                if row.get("error_code") else None
            ),
        }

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

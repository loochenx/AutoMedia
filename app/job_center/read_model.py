"""Read model that shapes job, media and resource rows for the console."""

import base64
import json
import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional

from app.pipeline_store import iso, utcnow
from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.task_status import can_select_task_candidate, task_status_fields
from app.domain import normalize_share_url, transfer_label, transfer_type_for_url

from .operations import OPERATIONS, Operation
from .constants import (
    ACTIVE_STATES,
    FUNCTIONS,
    FUNCTION_LABELS,
    MEDIA_STATE_ALIASES,
    MODULES,
    PIPELINE_FUNCTIONS,
    PIPELINE_FUNCTION_SQL,
    PIPELINE_STAGE_INDEX,
    PIPELINE_STATE_SQL,
    STAGE_FUNCTIONS,
    STATE_ORDER,
    TERMINAL_STATES,
    _safe,
)
from .center import JobCenter
from .store import JobStore

if TYPE_CHECKING:
    # 只在类型检查时引入：RequestConnection 靠 __getattr__ 转发给真正的
    # sqlite3.Connection，运行时不需要这个类，这里导入也不会产生循环导入。
    from app.runtime import RequestConnection


class JobReadModel:
    def __init__(
        self, conn: "sqlite3.Connection | RequestConnection", pipeline: Any, store: JobStore,
        *, retry_presentation: Callable[[str], dict] | None = None,
        retry_video_size: Callable[[str], dict] | None = None,
    ):
        self.conn = conn
        self.pipeline = pipeline
        self.store = store
        self.retry_presentation = retry_presentation
        self.retry_video_size = retry_video_size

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
        result = {
            module: dict.fromkeys(self.STATE_KEYS, 0) for module in MODULES
        }
        functions = {
            function: dict.fromkeys(self.STATE_KEYS, 0) for function in FUNCTIONS
        }
        pipeline_rows = self.conn.execute(
            f"""WITH base AS (
                    SELECT task.*,
                           (SELECT event.stage FROM pipeline_event event
                              WHERE event.task_id = task.id
                              ORDER BY event.created_at DESC, event.id DESC
                              LIMIT 1) AS last_event_stage
                      FROM pipeline_task task
                     WHERE task.history_hidden_at IS NULL AND NOT (
                       task.state IN ('adopted', 'cancelled', 'completed')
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
            key = self.STATE_KEY_ALIASES.get(
                row["state_group"], row["state_group"]
            )
            if key in result["media"]:
                result["media"][key] += int(row["n"])
            if key in functions[row["function_group"]]:
                functions[row["function_group"]][key] += int(row["n"])

        job_rows = self.conn.execute(
            """SELECT module, state, COUNT(*) AS n,
                      SUM(history_hidden_at IS NULL) AS visible_count,
                      MIN(COALESCE(next_run_at, created_at)) AS due
                 FROM job_run
                WHERE history_hidden_at IS NULL
                   OR state IN ('queued','waiting_retry','running')
                GROUP BY module, state"""
        ).fetchall()
        # Counts, clearable history and queue ages share one grouped read.
        # Hidden active jobs still contribute to the queue, as before, while
        # hidden history must never reappear in visible or clearable counts.
        clearable_jobs = clearable_failed = 0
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
            if key in functions[function]:
                functions[function][key] += visible
        clearable_media = int(self.conn.execute(
            """SELECT COUNT(*) FROM pipeline_task
               WHERE state IN ('adopted', 'cancelled', 'completed')
                 AND COALESCE(completed_at, updated_at) > COALESCE(
                     (SELECT media_cleared_before FROM job_center_clear_state WHERE id=1), '')""",
        ).fetchone()[0])
        return {
            "modules": result,
            "functions": functions,
            "queue": self._queue_summary_rows(job_rows),
            "attentionCount": sum(
                values["waitingUser"] + values["failed"]
                for values in result.values()
            ),
            "clearableCount": clearable_jobs + clearable_media,
            "clearableFailedCount": clearable_failed,
        }

    # 积压是报给人看的，所以按界面上的「功能」聚合，不按调度用的 lane。两者
    # 其实是同一个划分（一条 lane 就是一个 module），但界面上只该有一套名字：
    # 告警里写的「检索」，正是筛选条里那个「检索」。按 module 分组还顺带治了
    # 原先按 kind 白名单查询的漏洞——新增的作业种类忘了登记就统计不到。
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

    def clear_completed(self) -> Dict[str, Any]:
        return self.store.clear_completed()

    def clear_failed(self) -> Dict[str, Any]:
        return self.store.clear_failed()

    # 铃铛只认落了盘的失败——job_run 与 pipeline_task。运行日志是内存里的
    # 一个 deque，进程重启就空了；让铃铛去数它，重启后「3 条未读」当场变成
    # 0 条，这个数字被推翻一次，之后就没人再信它。
    def notifications(self, limit: int = 20) -> Dict[str, Any]:
        """失败的作业与任务，配一条「读到哪儿了」的水位线。"""
        bounded = max(1, min(int(limit), 100))
        read_before = self._notification_watermark()
        cutoff = self._timestamp(read_before)
        items = self.list(states=["failed"], limit=bounded)["items"]
        for item in items:
            item["unread"] = self._timestamp(item.get("updatedAt")) > cutoff
        return {
            "unread": self._unread_count(read_before),
            "readBefore": read_before,
            "items": items,
        }

    def mark_notifications_read(self) -> Dict[str, Any]:
        """把水位推到当前最新的那条失败上，而不是推到 now()。

        推到 now() 会把「这次请求发出之后、下一次轮询之前」新失败的那条一起
        标掉。那条从没在任何人眼前出现过，却已经算读过了——铃铛从此对它闭嘴。
        水位也只进不退：并发的两次标已读，晚到的那次不该把水位拉回去。
        """
        newest = self.conn.execute(
            """SELECT MAX(updated_at) FROM (
                 SELECT updated_at FROM job_run WHERE state = 'failed' AND history_hidden_at IS NULL
                 UNION ALL
                 SELECT updated_at FROM pipeline_task WHERE state = 'failed'
               )"""
        ).fetchone()[0]
        current = self._notification_watermark()
        target = max((value for value in (newest, current) if value), default=None)
        if target and target != current:
            with self.conn:
                self.conn.execute(
                    """UPDATE notification_read_state
                       SET read_before = ?, updated_at = ? WHERE id = 1""",
                    (target, iso()),
                )
        return {"unread": self._unread_count(target), "readBefore": target}

    def _notification_watermark(self) -> Optional[str]:
        row = self.conn.execute(
            "SELECT read_before FROM notification_read_state WHERE id = 1"
        ).fetchone()
        return row["read_before"] if row else None

    def _unread_count(self, read_before: Optional[str]) -> int:
        # 数的是整张表，不是上面截断过的那 20 条。清单只给最近的一屏，未读数
        # 不能跟着截断——否则第 21 条失败发生时，铃铛上的数字一动不动。
        watermark = read_before or ""
        return sum(
            int(self.conn.execute(
                f"SELECT COUNT(*) FROM {table} "
                "WHERE state = 'failed' AND history_hidden_at IS NULL AND updated_at > ?",
                (watermark,),
            ).fetchone()[0])
            for table in ("job_run", "pipeline_task")
        )

    def list(
        self,
        module: Optional[str] = None,
        function: Optional[str] = None,
        state: Optional[str] = None,
        source: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 100,
        states: Optional[Iterable[str]] = None,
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
                filters.append(
                    f"state_group IN ({','.join('?' for _ in expanded)})"
                )
                values.extend(expanded)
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
                       WHERE task.history_hidden_at IS NULL AND NOT (
                         task.state IN ('adopted', 'cancelled', 'completed')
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
            clauses: List[str] = ["history_hidden_at IS NULL"]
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
            if selected:
                clauses.append(
                    f"state IN ({','.join('?' for _ in selected)})"
                )
                params.extend(selected)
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
        gaps = self.pipeline.manual_pack_gaps(subscription_id)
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

        The checklist is the only surface that renders a scan's answer, and it
        used to be reachable only through the ``?scan=`` the dialog had just
        written.  Navigate away and the reading was stranded: the job had spent
        minutes of the account's 115 rate budget and the door to its result was
        gone.  Nothing marks a scan「已确认」-- what is still missing does that
        job better, since it also survives confirming half a pack.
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
            task = self.pipeline.retry_task(job_id.removeprefix("media:"))
            return self._media_item(task)
        if job_id.startswith(("resource:", "telegram:")):
            raise ValueError("历史子作业请从对应父作业重新执行")
        stored_id = job_id.removeprefix("job:")
        job = self.store.get(stored_id)
        if job["kind"] == "emby_sync":
            raise ValueError("旧 Emby 作业已保留，请扫描本地资产")
        if job['kind'] in {'strm_video_size_maintain', 'strm_video_sizes'}:
            if self.retry_video_size is None:
                raise ValueError('视频大小重试服务不可用')
            result = self.retry_video_size(stored_id)
            if not isinstance(result, dict) or not isinstance(result.get('jobId'), str):
                raise ValueError('视频大小重试结果无效')
            return {**self.detail('job:' + result['jobId']), 'jobId': result['jobId']}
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
            return self.detail(f"job:{new_job['id']}")
        return self._job_item(self.store.retry(stored_id))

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
            "canRetry": row["state"] == "failed" and not (row["kind"] == "emby_sync"),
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
                if not task.get("history_hidden_at")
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
                {"code": row.get("error_code"), "message": "资源查询失败或被限流"}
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
        submit_result = transfer.get("submit_result") or {}
        provider_result = (
            submit_result.get("result") if isinstance(submit_result, dict) else None
        )
        submit_has_remote_fact = bool(
            isinstance(provider_result, dict)
            and (
                provider_result.get("provider_receive_id")
                or provider_result.get("providerReceiveId")
                or provider_result.get("provider_file_refs")
                or provider_result.get("providerFileRefs")
                or provider_result.get("duplicate")
            )
        )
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
            "canResubmit": (
                (failure_code == "share_receive_rejected" and transfer.get("provider_code") == "4200045")
                or (failure_code == "share_not_receivable" and transfer.get("provider_code") == "4100018")
                or failure_code in {
                    "access_code_invalid", "share_invalid", "share_expired",
                    "share_cancelled",
                }
            ) and not (
                transfer.get("provider_receive_id")
                or transfer.get("provider_file_refs")
                or transfer.get("discovered_files")
                or submit_has_remote_fact
            ),
        }

    def _media_item(self, task: Dict[str, Any], include_transfer: bool = False) -> Dict[str, Any]:
        pipeline_state = task["state"]
        legacy_disabled = str(task.get("completion_policy") or "").startswith("legacy_")
        function = self._pipeline_function(task)
        # 「已由其他来源入库」也是走到头了。漏掉它，任务会因为既没有租约也没有
        # 下次运行时间而被算成「排队中」——一条永远不会开始的排队。
        delivery_held = (
            bool(task.get("delivery_hold_reason"))
            and task.get("completion_policy") not in {"legacy_emby", "legacy_dual"}
            and pipeline_state not in {"completed", "adopted", "cancelled"}
        )
        reservation_retry_blocked = (
            DeliveryReservationService.requires_manual_reconciliation(task)
        )
        if delivery_held:
            state = "waiting_user"
        elif pipeline_state in {"completed", "adopted"}:
            state = "succeeded"
        elif pipeline_state == "failed":
            state = "failed"
        elif pipeline_state == "cancelled":
            state = "cancelled"
        elif pipeline_state == "awaiting_selection":
            state = "waiting_user"
        elif pipeline_state == "waiting_resource":
            # 资源库一条候选都没匹配上，卡片上没有任何人能点的东西。说成
            # 「等待人工」是在催一件人做不了的事——见 PIPELINE_STATE_SQL。
            state = "waiting_resource"
        elif task.get("next_run_at"):
            state = "waiting_retry"
        elif task.get("lease_until") or pipeline_state in {
            "searching", "transferring", "organizing",
            "generating_strm", "awaiting_delivery",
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
            "canRetry": not legacy_disabled and (
                delivery_held
                or (bool(task.get("retryable")) and not reservation_retry_blocked)
            ),
            "canCancel": (not delivery_held) and pipeline_state in {
                "pending_search", "waiting_resource", "awaiting_selection", "pending_transfer", "failed"
            },
            # 等待资源 means the catalog matched nothing at all, so there has
            # never been anything for 选源 to show there.
            "canSelectCandidate": can_select_task_candidate(task) and not reservation_retry_blocked,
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
        presentation = None
        presentation_reason = None
        receipt_id = task.get("delivery_receipt_id")
        status_task = dict(task)
        if isinstance(receipt_id, str) and receipt_id:
            row = self.conn.execute(
                """SELECT receipt.committed_at AS asset_delivered_at,
                          observation.state,observation.updated_at,
                          observation.checked_at,observation.result_json,
                          observation.last_error
                     FROM asset_delivery_receipt receipt
                LEFT JOIN presentation_observation observation
                       ON observation.source_receipt_id=receipt.id
                    WHERE receipt.id=? AND receipt.task_id=?""",
                (receipt_id, task["id"]),
            ).fetchone()
            if row is not None:
                value = dict(row)
                status_task["asset_delivered_at"] = value.pop("asset_delivered_at")
                presentation = value if value.get("state") else None
                try:
                    parsed = json.loads(value.get("result_json") or "{}")
                except (TypeError, ValueError):
                    parsed = {}
                presentation_reason = (
                    parsed.get("reason") if isinstance(parsed, dict) else None
                ) or value.get("last_error")
        result.update(
            task_status_fields(
                status_task,
                presentation=presentation,
                presentation_reason=(
                    presentation_reason if isinstance(presentation_reason, str) else None
                ),
            )
        )
        if delivery_held:
            # Existing failure rendering is intentionally reused by the list,
            # detail and notification cards.  The hold reason is not a failed
            # transfer, but it is the actionable explanation users need.
            result["error"] = {
                "code": result.get("deliveryHoldCode") or "delivery_maintenance_hold",
                "message": _safe(
                    result.get("deliveryHoldReason")
                    or task.get("failure_detail")
                    or "交付已暂停，维护完成后可恢复"
                ),
            }
        if include_transfer:
            transfer = self._transfer_summary(task)
            if transfer:
                result.update(transfer)
                if (
                    task.get("delivery_reservation_id")
                    and pipeline_state == "failed"
                    and task.get("failure_stage") == "transfer"
                ):
                    result["canRetry"] = bool(result.get("canResubmit"))
        if legacy_disabled and pipeline_state not in {"completed", "adopted", "cancelled"}:
            result.update(canRetry=False, canSelectCandidate=False, canResubmit=False,
                          error={"code": "historical_task", "message": "历史任务仅供查阅，请通过当前订阅创建任务"})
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
                for event in self.pipeline.store.progress_events(task_id)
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

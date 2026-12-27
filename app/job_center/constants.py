"""Shared constants, helpers and control-flow exceptions for the job center.

Split out of the former single-module job_center so JobStore, JobCenter and
JobReadModel can live in their own files without duplicating this table of
lane, module and pipeline mappings.
"""

import json
import logging
import sqlite3
from typing import Any, Dict, Mapping, Optional

from app.application.delivery_reservation import TRANSFER_RECONCILIATION_CODES
from app.security import redact_sensitive


logger = logging.getLogger("job_center")

ACTIVE_STATES = {
    "queued", "running", "waiting_user", "waiting_resource", "waiting_retry",
}
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
MODULES = ("media", "resources", "sync", "system")
FUNCTIONS = ("search", "transfer", "organize", "strm", "delivery", "sync", "system")
LANE_KINDS = {
    "system": {
        "subscription_reconcile", "subscription_restart", "batch_retry", "runtime_maintenance",
        "strm_rebuild", "strm_generate", "metadata_scrape", "temp_organize",
        "temp_import_preview", "temp_import_apply", "temp_import_run",
        "series_status", "asset_root_register", "asset_inventory_scan", "episode_inventory_backfill", "episode_mapping_rematch",
        "strm_video_sizes",
    },
    "resources": {
        "episode_gap_search", "episode_gap_review", "resource_feed_sync", "resource_prewarm", "subscription_resource_refresh", "pansou_search",
        "resource_link_check", "resource_permanent_recheck", "share_cherry_pick",
        "season_alias_probe", "episode_metadata_sync", "episode_source_projection",
        "resource_reparse", "upgrade_track_probe", "upgrade_catalog_search",
    },
    "sync": {
        "telegram_sync", "telegram_recent_index",
        "telegram_access_code_backfill", "telegram_access_code_reconcile",
        "telegram_index_clear",
    },
}
_TELEGRAM_REACHABILITY_FAILURE = {
    "module": "sync",
    "kind": "telegram_sync",
    "state": "failed",
    "target_type": "telegram_channel",
    "failure_code": "telegram_unreachable",
}


def _matches_fields_sql(fields: Mapping[str, str]) -> str:
    return " AND ".join(f"job_run.{column} IS '{value}'" for column, value in fields.items())


# Only close a transient Telegram alert after the same channel and mode has
# actually succeeded. A different channel or a running retry is not evidence.
# SQLite can evaluate both sides of AND in aggregate expressions. CASE keeps
# the correlated history lookup off the hot path for unrelated jobs.
_RESOLVED_TELEGRAM_FAILURE_SQL = f"""(CASE WHEN {_matches_fields_sql(_TELEGRAM_REACHABILITY_FAILURE)}
    AND job_run.target_id IS NOT NULL
    THEN EXISTS (
        SELECT 1 FROM job_run recovered
         WHERE recovered.module = 'sync' AND recovered.kind = 'telegram_sync'
           AND recovered.state = 'succeeded'
           AND recovered.target_type = job_run.target_type
           AND recovered.target_id = job_run.target_id
           AND recovered.mode IS job_run.mode
           AND recovered.completed_at > job_run.updated_at
    ) ELSE 0 END)"""
# Clearing completed jobs may hide a recovery receipt, but must not delete
# the proof and make the resolved alert reappear.
JOB_RETAIN_RECOVERY_PROOF_SQL = """(job_run.module = 'sync' AND job_run.kind = 'telegram_sync'
    AND job_run.state = 'succeeded' AND job_run.target_type = 'telegram_channel'
    AND EXISTS (
        SELECT 1 FROM job_run prior
         WHERE prior.module = 'sync' AND prior.kind = 'telegram_sync'
           AND prior.state = 'failed' AND prior.failure_code = 'telegram_unreachable'
           AND prior.target_type = job_run.target_type AND prior.target_id = job_run.target_id
           AND prior.mode IS job_run.mode AND prior.updated_at < job_run.completed_at
    ))"""
JOB_HISTORY_VISIBLE_SQL = (
    "history_hidden_at IS NULL"
    " AND retired_at IS NULL"
    f" AND NOT {_RESOLVED_TELEGRAM_FAILURE_SQL}"
)


def is_resolved_job_history(conn: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
    if not all(row.get(column) == value for column, value in _TELEGRAM_REACHABILITY_FAILURE.items()):
        return False
    return conn.execute(
        f"SELECT 1 FROM job_run WHERE id = ? AND {_RESOLVED_TELEGRAM_FAILURE_SQL}", (row["id"],),
    ).fetchone() is not None


# Telegram can occasionally wait indefinitely while Telethon reconnects.  A
# bounded idle period is required because JobCenter intentionally has one
# worker; otherwise a disconnected channel blocks asset scanning and subscription
# reconciliation behind it. A busy channel can legitimately take longer than
# two minutes to finish 5000 messages, so each progress report resets the timer.
TELEGRAM_SYNC_TIMEOUT_SECONDS = 120
# 连不上 Telegram 属于「暂时失败」，子作业会带着退避一直挂着 pending，父作业跟着
# 一路 defer——代理一旦断掉，队列里就永远躺着几个「等待中」的作业，谁也不会失败，
# 也就没人知道索引已经停了。所以给重试记一个上限，触顶就报失败。
#
# 只数次数是不够的：子作业自己的退避会一路涨到六小时，但父作业每次超时都按 30 秒
# 重排，两分钟一轮，光靠次数六轮十五分钟就触顶了——一次代理重启就要人工救。所以
# 次数和时长要同时满足：至少试过六次，而且这一轮同步已经卡了一小时以上。
TELEGRAM_SYNC_MAX_ATTEMPTS = 6
TELEGRAM_SYNC_MIN_STALL_SECONDS = 3600
# 触顶之后那条失败消息要说人话，而「出不去」和「自家代码炸了」的下一步动作完全
# 不同。``_classify_sync_error`` 认不出来的异常一律落到 ``telegram_<类名>`` 并按
# 「暂时失败」重试——这个兜底对重试策略是对的（未知错误不该永久停掉一个频道），
# 但它同样会攒满六次触顶，于是一个 ``ValueError`` 也照样报成「请检查代理到
# Telegram 的出口」。生产上真发生过：09-05 那两条 ``telegram_valueerror`` 是解析
# 分享链接时抛的，代理一直是好的，照这句话去查等于白查一天。
TELEGRAM_EGRESS_FAILURE_CODES = frozenset({
    "telegram_unreachable",
    "telegram_connection_error",
    "telegram_server_error",
    "telegram_sync_timeout",
    "flood_wait",
})
FUNCTION_LABELS = {
    "search": "检索",
    "transfer": "转存",
    "organize": "整理",
    "strm": "STRM",
    "delivery": "交付",
    "sync": "同步与索引",
    "system": "系统作业",
}
# 排在最前的是「你不动它就不会动」的两种：等人选源、已经失败。等待资源排在
# 运行与排队之后——它会自己等到资源出现，没有人需要为它做什么。
STATE_ORDER = {
    "waiting_user": 0,
    "failed": 1,
    "running": 2,
    "queued": 3,
    "waiting_retry": 4,
    "waiting_resource": 5,
    "succeeded": 6,
    "cancelled": 7,
}

# 一条媒体任务走到头会写成 completed（自己跑完）或 adopted（别处已经入库），
# 界面上都是同一段「已完成」；按状态筛选时要把这两种一起带上。
MEDIA_STATE_ALIASES = {"succeeded": ("succeeded", "completed", "adopted")}

# Task-center visibility is separate from subscription history and recovery.
# A new task update invalidates a dismissal, so subsequent failures reappear.
# Clearing history must not remove the only route to an unresolved transfer.
# Re-evaluate old dismissals too, without deleting receipts or updating the task version.
# Match DeliveryReservationService.requires_manual_reconciliation, including
# non-share downloads. Empty codes must not turn the dismissal predicate NULL.
TRANSFER_REVIEW_SQL = f"""
delivery_reservation_id IS NOT NULL AND failure_stage IS 'transfer'
AND COALESCE(failure_code,'') IN ({", ".join(repr(code) for code in sorted(TRANSFER_RECONCILIATION_CODES))})
"""
CURRENT_DEMAND_SQL = """EXISTS (SELECT 1 FROM subscription sub WHERE sub.id=task.subscription_id
              AND sub.enabled=1 AND sub.archived_at IS NULL
              AND (task.media_kind='movie' OR (
                (sub.season=task.season OR (sub.season IS NULL AND task.season>0))
                AND task.episode>=COALESCE(sub.start_episode,1))))
  AND NOT EXISTS (
    SELECT 1 FROM delivery_reservation d
    JOIN asset_root r ON r.id=d.root_id AND r.binding_version=d.binding_version
    JOIN media_asset a ON a.root_id=r.id AND a.state='present' AND a.last_seen_scan_id=r.published_scan_id
    JOIN episode_inventory_asset i ON i.asset_version_id=a.current_version_id AND i.binding_version=r.binding_version
    WHERE d.id=task.delivery_reservation_id AND task.media_kind='tv'
      AND i.tmdb_id=task.tmdb_id AND i.season=task.season AND i.episode=task.episode
      AND NOT EXISTS (SELECT 1 FROM asset_scan_issue issue
                      WHERE issue.scan_id=a.last_seen_scan_id AND issue.path=a.path)
  )"""
DISMISSIBLE_FAILURE_SQL = f"""
task.state = 'failed' AND NOT (
  (COALESCE(task.delivery_hold_reason,'')='identity_original_transfer_review'
   OR COALESCE(task.failure_code,'') IN (
     'identity_prior_acquisition_requires_reconciliation','transfer_timeout',
     'file_identity_unconfirmed','file_not_matched','file_target_conflict'
   )
   OR ({TRANSFER_REVIEW_SQL}))
  AND substr(COALESCE(task.completion_policy,''),1,7)<>'legacy_'
  AND ({CURRENT_DEMAND_SQL})
)
"""
PIPELINE_VISIBLE_SQL = f"""
task.history_hidden_at IS NULL
AND NOT (
  task.state IN ('adopted', 'cancelled', 'completed')
  AND COALESCE(task.completed_at, task.updated_at) <= COALESCE(
    (SELECT media_cleared_before FROM job_center_clear_state WHERE id = 1), ''
  )
)
AND NOT (
  {DISMISSIBLE_FAILURE_SQL} AND EXISTS (
    SELECT 1 FROM job_center_media_dismissal dismissed
     WHERE dismissed.task_id = task.id
       AND dismissed.task_updated_at = task.updated_at
  )
)
"""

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
    "pending_delivery": 10,
    "awaiting_delivery": 11,
    "completed": 12,
    "adopted": 12,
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
    "pending_delivery": "delivery",
    "awaiting_delivery": "delivery",
    "completed": "delivery",
    "adopted": "delivery",
}

STAGE_FUNCTIONS = {
    "search": "search", "searching": "search", "pending_search": "search",
    "reconcile": "search", "fetch": "search",
    "transfer": "transfer", "transferring": "transfer", "pending_transfer": "transfer",
    "organize": "organize", "organizing": "organize", "pending_organize": "organize",
    "strm": "strm", "generating_strm": "strm", "pending_strm": "strm",
    "delivery": "delivery", "awaiting_delivery": "delivery", "pending_delivery": "delivery",
}

PIPELINE_RUNNING_STATES = (
    "searching", "transferring", "organizing", "generating_strm", "awaiting_delivery",
)

PIPELINE_STATE_SQL = f"""
CASE
  -- The durable hold is intentionally independent from the pipeline state:
  -- recovery needs that state unchanged, while people need to see attention.
  WHEN delivery_hold_reason IS NOT NULL
       AND COALESCE(completion_policy, '') NOT IN ('legacy_emby', 'legacy_dual')
       AND state NOT IN ('completed', 'adopted', 'cancelled') THEN 'waiting_user'
  WHEN episode_hold_reason IS NOT NULL
       AND state NOT IN ('completed', 'adopted', 'cancelled') THEN 'waiting_resource'
  WHEN state = 'failed' THEN 'failed'
  -- 终态先判。走到头的任务身上常留着上一轮排期的 next_run_at，谁也不会去清它；
  -- 把 next_run_at 的分支放在前面，已入库的一集就会被报成「等待重试」。
  WHEN state IN ('adopted', 'cancelled', 'completed') THEN state
  -- 「等待资源」和「待选源」是两件事，此前挤在同一个状态里，界面上一律
  -- 写成「等待人工」。可资源库里根本没有候选，卡片也只给得出取消和查看订阅
  -- ——催的是一件人做不了的事。它等的是资源入库，资源一到 wake_waiting_resources
  -- 自己会把它叫醒。
  WHEN state = 'awaiting_selection' THEN 'waiting_user'
  WHEN state = 'waiting_resource' THEN 'waiting_resource'
  -- 运行中的状态同样要排在 next_run_at 前面，和上面的终态是同一个道理，只是
  -- 当时只修了终态那一半。store.release() 每轮结束都写 next_run_at——转存阶段
  -- 就是 30 或 120 秒后再来一次——所以它是排期，不是退避。放在后面判，正在转
  -- 存的一集会被报成「等待重试」，界面上看起来像出了错，其实一次失败都没有。
  WHEN state IN ({", ".join(repr(state) for state in PIPELINE_RUNNING_STATES)})
       OR lease_until IS NOT NULL THEN 'running'
  -- 剩下带 next_run_at 的才是真退避：pending_transfer 上那条「PanSou 链接检测
  -- 暂时不可用，将在缓存过期后重试」就是这一档。
  WHEN next_run_at IS NOT NULL THEN 'waiting_retry'
  ELSE 'queued'
END
"""

PIPELINE_FUNCTION_SQL = """
CASE
  -- An adopted task did reach the library, just not by its own hand.
  WHEN state IN ('completed', 'adopted') THEN 'delivery'
  WHEN state = 'failed' AND failure_stage IN ('transfer', 'transferring', 'pending_transfer') THEN 'transfer'
  WHEN state = 'failed' AND failure_stage IN ('organize', 'organizing', 'pending_organize') THEN 'organize'
  WHEN state = 'failed' AND failure_stage IN ('strm', 'generating_strm', 'pending_strm') THEN 'strm'
  WHEN state = 'failed' AND failure_stage IN ('delivery', 'awaiting_delivery', 'pending_delivery') THEN 'delivery'
  WHEN state = 'failed' AND failure_stage IN ('search', 'searching', 'pending_search', 'reconcile') THEN 'search'
  WHEN state = 'cancelled' AND last_event_stage IN ('transfer', 'transferring') THEN 'transfer'
  WHEN state = 'cancelled' AND last_event_stage IN ('organize', 'organizing') THEN 'organize'
  WHEN state = 'cancelled' AND last_event_stage IN ('strm', 'generating_strm') THEN 'strm'
  WHEN state = 'cancelled' AND last_event_stage IN ('delivery', 'awaiting_delivery') THEN 'delivery'
  WHEN state = 'cancelled' AND last_event_stage IN ('search', 'searching', 'reconcile') THEN 'search'
  WHEN state = 'failed' OR state = 'cancelled' THEN 'search'
  ELSE CASE state
    WHEN 'pending_transfer' THEN 'transfer'
    WHEN 'transferring' THEN 'transfer'
    WHEN 'pending_organize' THEN 'organize'
    WHEN 'organizing' THEN 'organize'
    WHEN 'pending_strm' THEN 'strm'
    WHEN 'generating_strm' THEN 'strm'
    WHEN 'pending_delivery' THEN 'delivery'
    WHEN 'awaiting_delivery' THEN 'delivery'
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


class _CancelledAtCheckpoint(Exception):
    pass


class _JobDeferred(Exception):
    pass


class _JobExecutionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def pipeline_title(task: Dict[str, Any]) -> str:
    if task.get("media_kind") == "movie":
        return task["title"]
    return (
        f"{task['title']} S{int(task.get('season') or 0):02d}"
        f"E{int(task.get('episode') or 0):02d}"
    )

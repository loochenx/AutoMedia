"""Read aired subscription gaps and refresh eligibility from one local inventory generation."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Literal

from app.application.delivery_reservation import DeliveryReservationService
from app.application.subscription_progress import Episode, subscription_progress
from app.contracts.task_status import requires_episode_source_review, task_status_fields
from app.domain import SETTLED_STATE_SQL
from app.pipeline_store.resource_waits import resource_waits
from app.services.gap_activity import ACTIVE, episode_activity
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.gap_insights import review_gap, source_outcomes
from app.services.library_inventory import InventoryUnavailable, LibraryInventory


if TYPE_CHECKING:
    from app.services.pipeline import PipelineEngine


GapGroup = Literal["waiting", "unavailable", "review", "protected", "processing"]
GapFilter = Literal["all", "waiting", "unavailable", "review", "protected", "processing"]


def _missing(
    conn: sqlite3.Connection, inventory: LibraryInventory, subscription_ids: set[str] | None = None,
    *, require_inventory: bool = True,
) -> tuple[list[tuple[dict, set[Episode]]], int]:
    """Share schedule, scope and cross-numbering inventory semantics with subscription progress."""
    scope = json.dumps(sorted(subscription_ids)) if subscription_ids is not None else None
    subscriptions = [dict(row) for row in conn.execute(
        """SELECT * FROM subscription
           WHERE kind='tv' AND enabled=1 AND archived_at IS NULL AND reconcile_token IS NULL
             AND (? IS NULL OR id IN (SELECT value FROM json_each(?)))
           ORDER BY title, id""", (scope, scope),
    )]
    if not subscriptions:
        return [], 0

    tmdb_ids = {sub["tmdb_id"] for sub in subscriptions}
    try:
        library = inventory.local_reader()
        if len(tmdb_ids) == 1:
            tmdb_id = next(iter(tmdb_ids))
            presence = {("tv", tmdb_id): library.present_episodes(tmdb_id)}
        else:
            _, presence, _ = library.presence_snapshot(set())
    except InventoryUnavailable:
        # The list view can report a blocked count. A scoped verification must
        # never tell a worker that an unreadable inventory has no gaps.
        if subscription_ids is not None and require_inventory:
            raise
        return [], len(subscriptions)

    ids = json.dumps(sorted(tmdb_ids))
    episodes: dict[int, list[dict]] = {}
    for row in conn.execute(
        """SELECT tmdb_id,season,episode,air_date,fetched_at FROM tmdb_episode_cache
           WHERE tmdb_id IN (SELECT value FROM json_each(?))""", (ids,),
    ):
        episodes.setdefault(row["tmdb_id"], []).append(dict(row))
    schedules = {row["tmdb_id"]: dict(row) for row in conn.execute(
        "SELECT * FROM tmdb_subscription_schedule WHERE tmdb_id IN (SELECT value FROM json_each(?))", (ids,),
    )}
    gaps = []
    for sub in subscriptions:
        tmdb_id = sub["tmdb_id"]
        progress = subscription_progress(
            sub, episodes.get(tmdb_id, []), presence.get(("tv", tmdb_id), set()), schedules.get(tmdb_id),
        )
        if progress.missing:
            gaps.append((sub, progress.missing))
    return gaps, 0


def verified_gap_ids(conn: sqlite3.Connection, inventory: LibraryInventory, tasks: list[dict]) -> set[str]:
    """Intersect pre-transfer tasks with verified missing episodes, never with unknown inventory."""
    if not tasks:
        return set()
    with CatalogQuery(conn).snapshot():
        gaps, _ = _missing(conn, inventory, {task["subscription_id"] for task in tasks})
    missing = {(sub["id"], sub["tmdb_id"]): episodes for sub, episodes in gaps}
    return {
        task["id"] for task in tasks
        if (task["season"], task["episode"]) in missing.get((task["subscription_id"], task["tmdb_id"]), ())
    }


def _gap_tasks(conn: sqlite3.Connection, subscription_ids: list[str]) -> dict[tuple[str, int, int], dict]:
    # Prefer the active owner over completed history for the same episode.
    tasks: dict[tuple[str, int, int], dict] = {}
    for row in conn.execute(
        f"""SELECT t.id,t.subscription_id,t.season,t.episode,t.media_kind,t.created_at,t.state,
                   t.failure_code,t.failure_stage,t.delivery_reservation_id,t.episode_hold_reason,
                   t.delivery_hold_reason,t.completion_policy,t.lease_until,t.next_run_at,t.transfer_job_id,
                   p.next_search_at,p.status AS gap_status
            FROM pipeline_task t LEFT JOIN episode_gap_plan p ON p.task_id=t.id
            WHERE t.subscription_id IN (SELECT value FROM json_each(?))
              AND t.media_kind='tv' AND t.history_hidden_at IS NULL AND t.state<>'cancelled'
            ORDER BY t.state IN {SETTLED_STATE_SQL}, t.updated_at DESC,t.id DESC""",
        (json.dumps(subscription_ids),),
    ):
        key = row["subscription_id"], row["season"], row["episode"]
        if key not in tasks:
            tasks[key] = dict(row)
    from app.application.subscription_attention import watch_reasons
    reasons = watch_reasons(conn, [t["id"] for t in tasks.values() if t["state"] in {"failed", "awaiting_selection"} or t["delivery_hold_reason"]])
    for task in tasks.values():
        task["watch_reason"] = reasons.get(task["id"])
    return tasks


def _state(task: dict | None, wait: dict, can_search: bool) -> tuple[GapGroup, str]:
    if task is None:
        return "waiting", "已播出，等待订阅核对并创建任务"
    state = task["state"]
    if state in ("completed", "adopted"):
        return "review", "原任务已完成，库存未找到本集，请核对交付记录"
    if task.get("watch_reason") == "no_selectable_source":
        return "unavailable", "等待其他来源，未发起转存"
    if task.get("watch_reason") == "incomplete_history":
        return "protected", "历史下载清单不完整，无法核验本集，未重新下载"
    if task.get("watch_reason"):
        return "protected", "已有转存记录，未重新提交"
    if task.get("failure_code") == "identity_prior_acquisition_requires_reconciliation":
        return "review", "同一资源有下载记录，可先核验历史文件"
    status = task_status_fields(task)
    if status["deliveryHeld"]:
        return "review", status["deliveryHoldReason"]
    if task["episode_hold_reason"] == "scheduled":
        return "waiting", "等待计划播出"
    if task["episode_hold_reason"]:
        return "waiting", "等待确认本集播出时间"
    if requires_episode_source_review(task):
        return "review", "请先核对原转存文件，确认缺集后再换源"
    if DeliveryReservationService.requires_manual_reconciliation(task):
        return "review", "原转存结果尚未确认，请核对 115 回执"
    if state == "awaiting_selection":
        return "review", "已找到候选资源，请选择来源"
    if wait.get("reason") == "source_numbering":
        return "review", "本剧有来源编号待核对，暂未确认覆盖本集"
    if wait.get("reason") == "link_backoff":
        return "processing", "等待自动核对资源链接"
    if can_search:
        if task["gap_status"] == "unavailable":
            return "unavailable", "已查的渠道暂未找到本集资源"
        if task["gap_status"] == "partial":
            return "waiting", "部分渠道未完成检索，等待重试"
        if task["gap_status"] == "unconfigured":
            return "waiting", "尚无可用的搜索渠道，请检查来源配置"
        return "waiting", "等待补搜可用资源"
    if state == "failed":
        return "review", "原任务失败，请查看任务并核对原因"
    return "processing", status["stateLabel"]


def _decision_label(task: dict | None, wait: dict) -> str | None:
    if not task:
        return None
    state = task["state"]
    if task.get("watch_reason") == "no_selectable_source":
        return None
    if state in {"completed", "adopted"}:
        return "查看交付记录"
    if task.get("failure_code") == "identity_prior_acquisition_requires_reconciliation":
        return "核验历史文件"
    if task_status_fields(task)["deliveryHeld"]:
        return "核对交付"
    if wait.get("reason") == "source_numbering":
        return "核对剧集编号"
    if requires_episode_source_review(task):
        return "核对原转存文件"
    if DeliveryReservationService.requires_manual_reconciliation(task):
        return "核对转存回执"
    if state == "awaiting_selection":
        return "选择资源"
    return "查看失败原因" if state == "failed" else None


def _load_history(conn: sqlite3.Connection, items: list[dict]) -> None:
    by_id = {item["taskId"]: item for item in items if item["taskId"]}
    if not by_id:
        return
    for row in conn.execute(
        """SELECT task_id,source,query,scope,checked_at AS checkedAt,hits,status
           FROM episode_gap_search WHERE task_id IN (SELECT value FROM json_each(?))
           ORDER BY checked_at DESC,source,query,scope""", (json.dumps(list(by_id)),),
    ):
        item = dict(row)
        by_id[item.pop("task_id")]["searches"].append(item)


def gap_page(
    conn: sqlite3.Connection, inventory: LibraryInventory, *, limit: int, offset: int, group: GapFilter,
    pipeline: PipelineEngine | None = None, subscription_id: str | None = None,
    season_filter: int | None = None, episode_filter: int | None = None,
) -> dict:
    from app.services.episode_gaps import searchable_tasks

    counts = {"all": 0, "waiting": 0, "unavailable": 0, "review": 0, "protected": 0, "processing": 0}
    searchable = 0
    items: list[dict] = []
    gap_ids: list[str] = []
    with CatalogQuery(conn).snapshot():
        gaps, blocked = _missing(conn, inventory, {subscription_id} if subscription_id else None, require_inventory=False)
        if gaps:
            tasks = _gap_tasks(conn, [sub["id"] for sub, _ in gaps])
            work = episode_activity(conn, {t["id"]: t["transfer_job_id"] for t in tasks.values()})
            eligible = {task["id"] for task in searchable_tasks(conn)}
            waits = resource_waits(conn, list(tasks.values()), automatic_search=inventory.configuration().resourcePrewarmScope != "disabled")
            for sub, episodes in gaps:
                for season, episode in sorted(episodes):
                    if (season_filter is not None and season != season_filter) or (episode_filter is not None and episode != episode_filter):
                        continue
                    task = tasks.get((sub["id"], season, episode))
                    task_id = task["id"] if task else None
                    if task_id:
                        gap_ids.append(task_id)
                    can_search = task_id in eligible
                    wait = waits.get(task_id or "", {})
                    category, reason = _state(task, wait, can_search)
                    operation = work.get(task_id or "")
                    if category == "unavailable" and not (task or {}).get("watch_reason") and operation and operation.get("resultScope") == "channels":
                        # The search returned links for the show, not an identified
                        # candidate for this episode. Keep the ordinary retry plan.
                        reason = "尚无已核对的本集资源"
                    active = bool(operation and operation["state"] in ACTIVE)
                    if active:
                        category = "processing"
                    label = _decision_label(task, wait) if category == "review" else None
                    can_search = can_search and not (task or {}).get("watch_reason") and not active and wait.get("reason") != "link_backoff"
                    searchable += int(can_search)
                    counts["all"] += 1
                    counts[category] += 1
                    if group not in ("all", category) or not offset < counts[group] <= offset + limit:
                        continue
                    items.append({
                        "subscriptionId": sub["id"], "title": sub["title"], "season": season, "episode": episode,
                        "watchReason": task.get("watch_reason") if task else None,
                        "episodeWork": operation, "requiresDecision": label is not None, "decisionLabel": label,
                        "taskId": task_id, "group": category, "reason": reason, "canSearch": can_search,
                        "firstSeenAt": task["created_at"] if task else None,
                        "nextSearchAt": wait.get("nextSearchAt") if can_search else None, "searches": [],
                    })
                    if (pipeline and task and requires_episode_source_review(task)
                            and not task["episode_hold_reason"] and not task["delivery_hold_reason"]):
                        review_gap(pipeline, task, sub, items[-1])
            _load_history(conn, items)
        outcomes = source_outcomes(conn, gap_ids)
    return {"total": counts[group], "counts": counts, "inventoryBlocked": blocked,
            "searchable": searchable, "items": items, "outcomes": outcomes}

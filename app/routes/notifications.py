"""The notification bell: failures that happened, and what is wrong right now.

Two different kinds of thing share one panel, and the difference between them
is the whole design:

``items`` are **events**.  A job failed at 03:14; that happened, it is on disk,
and it stays true forever.  These carry the unread watermark — the bell's job
is to say「这件事发生过，你被告知了一次」, which no other surface in the app
does.  首页 shows a failure count and 任务中心 lists them, but both forget the
moment you navigate away, and neither can tell a failure you have already seen
from one you have not.

``conditions`` are **state**.  115 is in a cooldown; Telegram is logged out.
These are true until they are not, and they deliberately do **not** count as
unread: a twenty-minute circuit breaker would otherwise hold the dot red for
twenty minutes, and a dot that is always red is not a dot.
"""

from typing import Any, Dict, List

from fastapi import APIRouter, Query

from app.config import env_setting
from app.contracts.api_console import NotificationAckResult, NotificationsResponse

# lane 的英文名只在调度里出现，报给人看要用界面上的说法。
_LANE_LABELS = {"system": "系统", "resources": "资源", "sync": "同步"}


def _halted_workers(services: Any) -> List[str]:
    """Background loops that should be running and are not.

    Nothing else in the product says this out loud.  A dead lane looks exactly
    like an idle one from every page: jobs sit in 排队中 and never start, and
    the only hint is a queue that stops moving.
    """
    if env_setting("DISABLE_WORKER").lower() in {"1", "true", "yes"}:
        return []
    halted: List[str] = []
    for label, task in (
        ("媒体流水线", getattr(services.pipeline, "worker_task", None)),
        ("定时调度", getattr(getattr(services, "scheduler", None), "task", None)),
    ):
        if task is None or task.done():
            halted.append(label)
    for lane, tasks in getattr(services.jobs, "worker_tasks", {}).items():
        if not tasks or any(task.done() for task in tasks):
            halted.append(f"{_LANE_LABELS.get(lane, lane)}作业")
    return halted


def _conditions(services: Any) -> List[Dict[str, Any]]:
    """当前不对劲的地方，一条一句话。

    115 的两条和全站告警条说的是同一件事，这是有意的：告警条只在页面顶部、
    只说 115，而这个面板要能一眼看完「现在有什么不对」。「尚未配置 115」
    不在其列——那是装到一半，不是出了故障，一台新装的机器不该开机就红着。
    """
    conditions: List[Dict[str, Any]] = []
    halted = _halted_workers(services)
    if halted:
        conditions.append({
            "id": "workers",
            "tone": "danger",
            "message": f"后台执行器已停止：{'、'.join(halted)}",
            "href": "/jobs?view=logs",
        })

    runtime = {
        row["drive_id"]: dict(row)
        for row in services.db_conn.execute(
            "SELECT * FROM pan115_runtime_state"
        ).fetchall()
    }
    for drive in services.db_cloud_repo.fetch_all():
        if drive["kind"] not in {None, "", "pan115"}:
            continue
        state = runtime.get(drive["id"], {})
        if state.get("credential_valid") == 0:
            conditions.append({
                "id": f"pan115:{drive['id']}:credential",
                "tone": "danger",
                "message": f"{drive['name']} 的 115 Cookie 已失效，转存与目录检查已暂停",
                "href": "/config?tab=115",
            })
        elif state.get("circuit_state") not in {None, "", "closed"}:
            conditions.append({
                "id": f"pan115:{drive['id']}:circuit",
                "tone": "warning",
                "message": f"{drive['name']} 触发 115 风控，请求已暂停等待冷却",
                "href": "/config?tab=115",
            })

    telegram = services.telegram_source.account_state()
    logged_in = services.telegram_source.is_logged_in(telegram.get("status"))
    if telegram.get("configured") and not logged_in:
        conditions.append({
            "id": "telegram",
            "tone": "warning",
            "message": "Telegram 未登录，频道索引已停",
            "href": "/config?tab=telegram",
        })
    return conditions


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/notifications")

    @router.get("", response_model=NotificationsResponse, response_model_exclude_unset=True)
    async def notifications(limit: int = Query(20, ge=1, le=100)):
        return {
            **services.job_read_model.notifications(limit=limit),
            "conditions": _conditions(services),
            "decisionInbox": True,
            "decisionDeepLinks": True,
        }

    @router.post("/read", response_model=NotificationAckResult, response_model_exclude_unset=True)
    async def mark_read():
        return services.job_commands.mark_notifications_read()

    @router.post("/clear", response_model=NotificationAckResult, response_model_exclude_unset=True)
    async def clear():
        return services.job_commands.clear_notifications()

    return router

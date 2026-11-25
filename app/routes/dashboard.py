from typing import Any

from fastapi import APIRouter

from app.api_utils import to_camel
from app.contracts.api_console import DashboardResponse
from app.contracts.api_responses import ConnectionStatus
from app.domain import FINISHED_STATE_VALUES
from app.services.library_inventory import InventoryUnavailable


def _drive_states(services: Any) -> list[dict[str, Any]]:
    runtime = {
        row["drive_id"]: dict(row)
        for row in services.db_conn.execute("SELECT * FROM pan115_runtime_state").fetchall()
    }
    capabilities = {
        row["drive_id"]: dict(row)
        for row in services.db_conn.execute("SELECT * FROM pan115_capability_probe").fetchall()
    }
    drives = []
    for drive in services.db_cloud_repo.fetch_all():
        state = runtime.get(drive["id"], {})
        capability = capabilities.get(drive["id"], {})
        account_state = str(capability.get("account_state") or "")
        capability_valid = {
            "ok": True,
            "invalid": False,
        }.get(account_state)
        drives.append({
            "id": drive["id"], "name": drive["name"], "kind": drive["kind"],
            "credentialConfigured": bool(drive["configs"].get("cookie") or drive["configs"].get("token")),
            "credentialValid": (
                None if state.get("credential_valid") is None and capability_valid is None
                else bool(state["credential_valid"]) if state.get("credential_valid") is not None
                else capability_valid
            ),
            "circuitState": state.get("circuit_state", "closed"), "circuitUntil": state.get("circuit_until"),
            "queueDepth": int(state.get("queue_depth") or 0), "lastRequestAt": state.get("last_request_at"),
            "loginApp": drive["configs"].get("loginApp") or capability.get("login_app") or "web",
            "capabilities": {
                "account": capability.get("account_state", "unknown"),
                "files": capability.get("files_state", "unknown"),
                "folders": capability.get("folders_state", "unknown"),
                "receiveHistory": capability.get("receive_history_state", "unknown"),
                "shareReceive": capability.get("share_receive_state", "unknown"),
            },
        })
    return drives


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/system/connections", response_model=ConnectionStatus)
    def connection_status():
        return {"pan115": [drive for drive in _drive_states(services) if drive["kind"] == "pan115"]}

    @router.get("/dashboard", response_model=DashboardResponse, response_model_exclude_unset=True)
    def dashboard():
        store = services.api_pipeline.store
        snapshots = services.library()
        counts = store.counts()
        try:
            inventory_status = snapshots.status()
            library_count = snapshots.media_count()
        except InventoryUnavailable as exc:
            inventory_status = {"source": "filesystem", "state": "unavailable", "reason": exc.code}
            library_count = None
        drives = _drive_states(services)
        telegram = services.api_telegram_source
        trend = store.import_trend()
        pansou_runtime = store.pansou_runtime()
        # 首页只需要「下一件事什么时候发生」，不需要整张计划表——那张表在
        # 「计划与维护」里，这里给一个时间和一个名字就够了。
        upcoming = services.db_conn.execute(
            """SELECT id, next_run_at FROM automation_schedule
                WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at != ''
                ORDER BY next_run_at LIMIT 1"""
        ).fetchone()
        next_run = (
            {"id": upcoming["id"], "at": upcoming["next_run_at"]} if upcoming else None
        )
        return {
            "connections": {
                "inventory": inventory_status,
                "pan115": drives, "pansou": {
                    "configured": bool(services.config.pansouAPIAddress),
                    "healthy": None if not pansou_runtime else bool(pansou_runtime.get("healthy")),
                    "authEnabled": bool(pansou_runtime.get("auth_enabled")),
                    "channelCount": int(pansou_runtime.get("channel_count") or 0),
                    "pluginCount": int(pansou_runtime.get("plugin_count") or 0),
                    "lastCheckedAt": pansou_runtime.get("last_checked_at"),
                    "errorCode": pansou_runtime.get("error_code"),
                    "resourceRefresh": services.api_pipeline.resource_refresh_overview(),
                },
                "tmdb": {"configured": bool(services.tmdb_client)},
                "telegram": {
                    **telegram.account_state(),
                    **telegram.stats(),
                },
            },
            "stats": {
                "subscriptions": len(services.db_subscription_repo.fetch_all()),
                "libraryItems": library_count,
                "activeTasks": sum(v for k, v in counts.items() if k not in FINISHED_STATE_VALUES),
                "completedTasks": counts.get("completed", 0), "failedTasks": counts.get("failed", 0),
                "importedRecently": trend["recent"], "importedPreviously": trend["previous"],
            },
            "nextRun": next_run,
            "recentImported": to_camel(store.list_tasks("completed", limit=8)),
            "recentFailed": to_camel(store.list_tasks("failed", limit=8)),
            "resources": services.api_pipeline.resources.stats(),
        }

    return router

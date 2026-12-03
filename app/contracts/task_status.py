"""Stable task status fields shared by stores and API read models."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from app.domain import STATE_LABELS, TaskState


_DELIVERY_HOLD_REASONS = {
    "identity_coordinates_review": "剧集编号待核对，请确认作品的编号关联后重试",
    "identity_original_transfer_review": "原转存可能已提交，请核对原请求的接收记录和文件",
    "identity_delivery_terms_missing": "历史任务缺少有效的目录或账户凭据，请核对原交付记录",
    "delivery_root_binding_invalid": "目录绑定待核对",
    "resource_evidence_changed": "资源编号已变，请核对原转存",
    "delivery_maintenance_hold": "维护中，暂缓交付",
    "delivery_configuration_changed": "交付配置已变，待核对",
    "delivery_context_changed": "交付配置已变，待核对",
    "delivery_binding_changed": "目录绑定已变，待核对",
    "delivery_account_changed": "云盘账号已变，待核对",
    "delivery_key_changed": "签名密钥已变，待核对",
    "delivery_task_drive_changed": "云盘来源已变，待核对",
    "delivery_task_identity_changed": "媒体身份已变，待核对",
    "delivery_organizer_source_changed": "源文件已变，待核对",
    "delivery_file_changed_after_verification": "待交付文件已变，待核对",
    "delivery_policy_unknown": "交付策略待核对",
    "original_file_mapping_changed": "原文件编号对应关系已变化，请核对后恢复",
    "original_file_content_changed": "原转存文件已变化，请核对文件后恢复",
    "original_file_target_unconfirmed": "原文件尚未唯一对应目标剧集，请核对编号",
    "original_file_interpretation_withdrawn": "原文件依赖的编号方案已撤回，请重新核对",
    "identity_library_asset_unconfirmed": "已有文件的资产身份尚未核实，请核对库存",
    "identity_candidate_source_changed": "所选来源已变化，请重新核对编号",
    "identity_candidate_not_resolved": "所选来源编号尚未确认，请核对后恢复",
    "identity_mapping_changed": "剧集对应关系已变化，原执行结果需要核对",
}


_FAILURE_MESSAGES = {
    "file_not_matched": (("转存完成后，未找到与本任务季集明确匹配的视频文件",), "未匹配到本集视频，请核对文件或换源。"),
    "season_unknown": (("这条资源的标题里没写第几季",), "季号未确认，请核对映射或换源。"),
    "offline_unconfirmed": (("115 离线任务结果未确认",), "下载结果未确认，请核对 115 任务和目录，勿重复提交。"),
    "transfer_timeout": (("115 下载 ",), "下载超时，请核对 115 任务和目录，勿重复提交。"),
    "share_receive_rejected": (("115 拒绝了转存请求", "115 拒绝了同一分享"), "115 拒绝转存，请检查云盘目录和登录状态。"),
}


def task_failure_message(code: str | None, detail: str | None) -> str | None:
    """Compact the public projection; callers keep raw events and sanitize input."""
    if not detail:
        return detail
    rule = _FAILURE_MESSAGES.get(code or "")
    if rule is None or not detail.startswith(rule[0]):
        return detail
    message = rule[1]
    if code == "share_receive_rejected":
        provider = re.search(r"错误码\s*[:：]?\s*(\d{1,10})", detail)
        if provider:
            message = message.rstrip("。") + f"（{provider[1]}）。"
    return message


def _legacy_label(state: str) -> str:
    try:
        return STATE_LABELS.get(TaskState(state), state)
    except ValueError:
        return state


def can_select_task_candidate(task: Mapping[str, Any]) -> bool:
    """Allow source correction only before any transfer has started."""
    if (str(task.get("completion_policy") or "").startswith("legacy_")
            or task.get("delivery_hold_reason") or task.get("episode_hold_reason")):
        return False
    return task.get("state") == "awaiting_selection" or (
        task.get("state") == "failed"
        and task.get("failure_stage") == "transfer"
        and task.get("failure_code") in {"season_unknown", "season_mismatch"}
        and not task.get("transfer_job_id")
        and not task.get("cloud_file_id")
        and not task.get("local_strm_path")
        and not task.get("lease_until")
    )


def requires_episode_source_review(task: Mapping[str, Any]) -> bool:
    return (
        task.get("state") == "failed"
        and task.get("media_kind") == "tv"
        and task.get("failure_code") in {"file_not_matched","file_identity_unconfirmed","file_target_conflict"}
        and bool(task.get("delivery_reservation_id"))
    )


def _delivery_hold_reason(value: Any) -> tuple[str | None, str | None]:
    """Keep the diagnostic code while presenting a short actionable reason."""
    if not isinstance(value, str) or not value:
        return None, None
    if value in _DELIVERY_HOLD_REASONS:
        return value, _DELIVERY_HOLD_REASONS[value]
    # Human-authored reasons are already appropriate for the UI.  Unknown
    # machine codes must not leak implementation names into customer-facing UI.
    if not value.replace("_", "").isascii():
        return value, value
    return value, "交付状态待核对"


def task_status_fields(task: Mapping[str, Any]) -> dict[str, Any]:
    """Render local delivery status and historical completion policies."""

    state = str(task.get("state") or "")
    policy = str(task.get("completion_policy") or "legacy_emby")
    delivery = task.get("asset_delivery_status")
    if not isinstance(delivery, str) or not delivery:
        delivery = "not_applicable" if policy.startswith("legacy_") else "unknown"

    state_label = _legacy_label(state)
    if policy == "asset_delivery_v1":
        if state in {"completed", "adopted"}:
            state_label = (
                "已交付" if delivery == "delivered" else "交付待核对"
            )
        elif state in {"pending_delivery", "awaiting_delivery"}:
            state_label = (
                "交付中"
                if task.get("business_stage") == "asset_delivery"
                else "验证中"
            )
    elif not policy.startswith("legacy_") and state in {"completed", "adopted"}:
        state_label = "策略待核对"

    delivered_at = task.get("asset_delivered_at")
    if not isinstance(delivered_at, str):
        delivered_at = None

    held_at = task.get("delivery_held_at")
    hold_code, hold_reason = _delivery_hold_reason(task.get("delivery_hold_reason"))
    delivery_held = (
        hold_code is not None
        and policy not in {"legacy_emby", "legacy_dual"}
        and state not in {"completed", "adopted", "cancelled"}
    )
    if delivery_held:
        # A maintenance hold keeps the original pipeline state so recovery can
        # resume from the frozen boundary.  It must still render as attention,
        # never as an in-flight or completed delivery.
        state_label = "待核对" if str(hold_code).startswith("identity_") else "交付暂停"

    episode_held = bool(task.get("episode_hold_reason")) and state not in {"completed", "adopted", "cancelled"}
    if episode_held and not delivery_held:
        state_label = "待播出" if task.get("episode_hold_reason") == "scheduled" else "排期待确认"

    return {
        "stateLabel": state_label,
        "completionPolicy": policy,
        "businessStage": task.get("business_stage"),
        "assetDeliveryStatus": delivery,
        "assetDeliveredAt": delivered_at,
        "deliveryHeld": delivery_held,
        "deliveryHoldCode": hold_code if delivery_held else None,
        "deliveryHoldReason": hold_reason,
        "deliveryHeldAt": held_at if delivery_held else None,
        **({"episodeHeld": True, "episodeHoldReason": task.get("episode_hold_reason")}
           if episode_held else {}),
    }

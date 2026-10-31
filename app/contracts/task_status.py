"""Stable task status fields shared by stores and API read models."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.domain import STATE_LABELS, TaskState


_DELIVERY_HOLD_REASONS = {
    "resource_evidence_changed": "资源编号证据已变化，请核对已有转存记录后恢复",
    "delivery_maintenance_hold": "交付已暂停，维护完成后可恢复",
    "delivery_configuration_changed": "交付配置已变化，请核对后恢复",
    "delivery_context_changed": "交付配置已变化，请核对后恢复",
    "delivery_binding_changed": "媒体目录绑定已变化，请核对后恢复",
    "delivery_account_changed": "云盘账号已变化，请核对后恢复",
    "delivery_key_changed": "签名密钥已变化，请核对后恢复",
    "delivery_task_drive_changed": "任务云盘来源已变化，请核对后恢复",
    "delivery_task_identity_changed": "任务媒体身份已变化，请核对后恢复",
    "delivery_organizer_source_changed": "整理后的源文件已变化，请核对后恢复",
    "delivery_file_changed_after_verification": "待交付文件已变化，请核对后恢复",
    "delivery_policy_unknown": "交付策略无法确认，请核对后恢复",
    "original_file_mapping_changed": "原文件编号对应关系已变化，请核对后恢复",
    "original_file_content_changed": "原转存文件已变化，请核对文件后恢复",
    "original_file_target_unconfirmed": "原文件尚未唯一对应目标剧集，请核对编号",
    "original_file_interpretation_withdrawn": "原文件依赖的编号方案已撤回，请重新核对",
    "identity_library_asset_unconfirmed": "已有文件的资产身份尚未核实，请核对库存",
    "identity_candidate_source_changed": "所选来源已变化，请重新核对编号",
    "identity_candidate_not_resolved": "所选来源编号尚未确认，请核对后恢复",
    "identity_mapping_changed": "剧集对应关系已变化，原执行结果需要核对",
}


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
    return value, "核对交付状态后恢复"


def task_status_fields(
    task: Mapping[str, Any],
    *,
    presentation: Mapping[str, Any] | None = None,
    presentation_reason: str | None = None,
) -> dict[str, Any]:
    """Render business status without relabelling legacy or unknown work.

    ``presentation=None`` is distinct from a known negative observation.  New
    asset-delivery tasks therefore expose ``unknown`` until the independent
    observer has a durable row; legacy tasks keep their historical semantics.
    """

    state = str(task.get("state") or "")
    policy = str(task.get("completion_policy") or "legacy_emby")
    delivery = task.get("asset_delivery_status")
    if not isinstance(delivery, str) or not delivery:
        delivery = "not_applicable" if policy.startswith("legacy_") else "unknown"

    state_label = _legacy_label(state)
    if policy == "asset_delivery_v1":
        if state in {"completed", "adopted"}:
            state_label = (
                "资产已交付" if delivery == "delivered" else "交付待核对"
            )
        elif state in {"pending_delivery", "awaiting_delivery"}:
            state_label = (
                "正在提交资产"
                if task.get("business_stage") == "asset_delivery"
                else "正在验证资产"
            )
    elif not policy.startswith("legacy_") and state in {"completed", "adopted"}:
        state_label = "策略待核对"

    if presentation is None:
        presentation_status = None if policy.startswith("legacy_") else "unknown"
        presentation_updated_at = None
        presentation_observed_at = None
    else:
        raw_status = presentation.get("state")
        presentation_status = (
            raw_status if isinstance(raw_status, str) and raw_status else "unknown"
        )
        raw_updated = presentation.get("updated_at")
        presentation_updated_at = raw_updated if isinstance(raw_updated, str) else None
        raw_checked = presentation.get("checked_at")
        presentation_observed_at = (
            raw_checked if isinstance(raw_checked, str) else presentation_updated_at
        )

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
        state_label = "交付已暂停"

    episode_held = bool(task.get("episode_hold_reason")) and state not in {"completed", "adopted", "cancelled"}
    if episode_held:
        state_label = "待播出" if task.get("episode_hold_reason") == "scheduled" else "播出日期待确认"

    return {
        "stateLabel": state_label,
        "completionPolicy": policy,
        "businessStage": task.get("business_stage"),
        "assetDeliveryStatus": delivery,
        "assetDeliveredAt": delivered_at,
        "presentationStatus": presentation_status,
        "presentationUpdatedAt": presentation_updated_at,
        "presentationObservedAt": presentation_observed_at,
        "presentationReason": presentation_reason,
        "deliveryHeld": delivery_held,
        "deliveryHoldCode": hold_code if delivery_held else None,
        "deliveryHoldReason": hold_reason,
        "deliveryHeldAt": held_at if delivery_held else None,
        **({"episodeHeld": True, "episodeHoldReason": task.get("episode_hold_reason")}
           if episode_held else {}),
    }

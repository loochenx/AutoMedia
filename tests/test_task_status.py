import pytest

from app.contracts.task_status import task_failure_message, task_status_fields


@pytest.mark.parametrize("code, detail, expected", [
    ("file_not_matched", "转存完成后，未找到与本任务季集明确匹配的视频文件：S01E08", "未匹配到本集视频，请核对文件或换源。"),
    ("share_receive_rejected", "115 拒绝了转存请求，错误码：4200045。请查看目录。", "115 拒绝转存，请检查云盘目录和登录状态（4200045）。"),
    ("offline_unconfirmed", "115 离线任务结果未确认，任务可能已提交。", "下载结果未确认，请核对 115 任务和目录，勿重复提交。"),
    ("transfer_timeout", "115 下载 超过等待时间", "下载超时，请核对 115 任务和目录，勿重复提交。"),
    ("file_not_matched", "管理员补充的具体原因", "管理员补充的具体原因"),
    ("future_failure", "外部错误需原样保留", "外部错误需原样保留"),
    ("file_not_matched", None, None),
    ("file_not_matched", "", ""),
])
def test_failure_projection_preserves_custom_reasons_and_uncertain_submit_warning(code, detail, expected):
    assert task_failure_message(code, detail) == expected


def test_legacy_task_keeps_original_completion_semantics():
    fields = task_status_fields({"state": "completed"})

    assert fields == {
        "stateLabel": "已入库",
        "completionPolicy": "legacy_emby",
        "businessStage": None,
        "assetDeliveryStatus": "not_applicable",
        "assetDeliveredAt": None,
        "presentationStatus": None,
        "presentationUpdatedAt": None,
        "presentationObservedAt": None,
        "presentationReason": None,
        "deliveryHeld": False,
        "deliveryHoldCode": None,
        "deliveryHoldReason": None,
        "deliveryHeldAt": None,
    }


def test_asset_delivery_is_labelled_without_claiming_presentation():
    fields = task_status_fields(
        {
            "state": "completed",
            "completion_policy": "asset_delivery_v1",
            "business_stage": "asset_delivered",
            "asset_delivery_status": "delivered",
            "asset_delivered_at": "2026-10-17T10:00:00+00:00",
        }
    )

    assert fields["stateLabel"] == "已交付"
    assert fields["presentationStatus"] == "unknown"
    assert fields["assetDeliveredAt"] == "2026-10-17T10:00:00+00:00"


def test_indexed_observation_exposes_time_and_reason():
    fields = task_status_fields(
        {
            "state": "completed",
            "completion_policy": "asset_delivery_v1",
            "asset_delivery_status": "delivered",
        },
        presentation={
            "state": "indexed",
            "updated_at": "2026-10-17T11:00:00+00:00",
        },
        presentation_reason="file_evidence_matches",
    )

    assert fields["presentationStatus"] == "indexed"
    assert fields["presentationObservedAt"] == "2026-10-17T11:00:00+00:00"
    assert fields["presentationReason"] == "file_evidence_matches"


def test_unknown_state_is_not_downgraded_to_a_success_label():
    fields = task_status_fields(
        {"state": "future_state", "completion_policy": "future_policy"},
        presentation={"state": "future_observation", "updated_at": None},
    )

    assert fields["stateLabel"] == "future_state"
    assert fields["assetDeliveryStatus"] == "unknown"
    assert fields["presentationStatus"] == "future_observation"


def test_contradictory_delivery_and_unknown_completion_policy_are_visible():
    contradictory = task_status_fields(
        {
            "state": "completed",
            "completion_policy": "asset_delivery_v1",
            "asset_delivery_status": "writing",
        }
    )
    unknown = task_status_fields(
        {"state": "completed", "completion_policy": "future_policy"}
    )

    assert contradictory["stateLabel"] == "交付待核对"
    assert unknown["stateLabel"] == "策略待核对"


def test_asset_delivery_progress_does_not_mention_emby():
    verifying = task_status_fields(
        {"state": "pending_delivery", "completion_policy": "asset_delivery_v1"}
    )
    committing = task_status_fields(
        {
            "state": "awaiting_delivery",
            "completion_policy": "asset_delivery_v1",
            "business_stage": "asset_delivery",
        }
    )

    assert verifying["stateLabel"] == "验证中"
    assert committing["stateLabel"] == "交付中"


def test_held_asset_delivery_is_visible_as_waiting_for_recovery():
    fields = task_status_fields(
        {
            "state": "pending_delivery",
            "completion_policy": "asset_delivery_v1",
            "delivery_held_at": "2026-10-18T10:00:00+00:00",
            "delivery_hold_reason": "交付已暂停，维护完成后可恢复",
        }
    )

    assert fields["stateLabel"] == "交付暂停"
    assert fields["deliveryHeld"] is True
    assert fields["deliveryHoldReason"] == "交付已暂停，维护完成后可恢复"


def test_held_unknown_policy_uses_readable_reason_but_keeps_machine_code():
    fields = task_status_fields(
        {
            "state": "awaiting_selection",
            "completion_policy": "future_delivery_policy",
            "delivery_hold_reason": "delivery_configuration_changed",
        }
    )

    assert fields["stateLabel"] == "交付暂停"
    assert fields["deliveryHeld"] is True
    assert fields["deliveryHoldCode"] == "delivery_configuration_changed"
    assert fields["deliveryHoldReason"] == "交付配置已变，待核对"


def test_legacy_or_terminal_rows_do_not_render_as_delivery_holds():
    legacy = task_status_fields({
        "state": "pending_delivery", "completion_policy": "legacy_emby",
        "delivery_hold_reason": "delivery_configuration_changed",
    })
    completed = task_status_fields({
        "state": "completed", "completion_policy": "future_delivery_policy",
        "delivery_hold_reason": "delivery_configuration_changed",
    })

    assert legacy["deliveryHeld"] is False
    assert completed["deliveryHeld"] is False


def test_new_nullable_columns_do_not_expand_unchanged_legacy_status_contract():
    original = {'state': 'completed', 'completion_policy': 'legacy_emby'}
    assert task_status_fields({**original, 'episode_hold_reason': None}) == task_status_fields(original)

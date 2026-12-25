import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.pan115 import CloudFile, Pan115Client, Pan115DirectoryError
from app.services.pipeline_transfer import TransferStage


def client(*responses):
    drive = Pan115Client("fixture-v6", "115", {})
    drive._request = AsyncMock(side_effect=[httpx.Response(200, json=row) for row in responses])
    drive._get_dir_id = AsyncMock(return_value="42")
    return drive


@pytest.mark.parametrize(
    "payload",
    [
        {"state": True, "count": 5},
        {"state": True, "count": 1, "data": []},
        {"state": True, "count": 0, "data": [], "cid": "43"},
        {"state": True, "count": 0, "data": [], "offset": 1},
        {"state": True, "count": 2, "data": [{"cid": "1", "n": "a"}] * 2},
    ],
)
def test_incomplete_directory_never_proves_empty(payload):
    with pytest.raises(Pan115DirectoryError):
        asyncio.run(client(payload).list("/work", strict=True, fresh=True))


def test_stability_samples_read_provider_twice():
    drive = client(
        *[
            {
                "state": True,
                "count": 1,
                "data": [{"fid": "1", "n": "video.mkv", "s": size, "pc": "p"}],
            }
            for size in (10, 20)
        ]
    )
    stage = object.__new__(TransferStage)

    async def observe():
        return [(await stage._snapshot_temp(drive, "/work")).files[0]["size"] for _ in range(2)]

    assert asyncio.run(observe()) == [10, 20]
    assert all(call.kwargs["bypass_cache"] for call in drive._request.await_args_list)


def test_exact_receipt_wins_over_share_text():
    drive = client(
        {
            "state": True,
            "data": [
                {"share_code": "abc", "receive_id": "old", "status": 3, "cid": "42"},
                {"share_code": "abc", "receive_id": "new", "status": 2, "cid": "42"},
            ],
        }
    )
    row = asyncio.run(drive.share_receive_status("abc", "42", provider_receive_id="new"))
    assert (row["providerReceiveId"], row["state"]) == ("new", "completed")


@pytest.mark.parametrize(
    "status,state",
    [(2, "completed"), ("11", "completed"), ("12", "pending"), ("9", "failed"), (True, "unknown")],
)
def test_offline_page_two_and_status(status, state):
    drive = client(
        *[
            {
                "state": True,
                "page": page,
                "page_count": 2,
                "tasks": [
                    {
                        "task_id": str(page),
                        "status": status,
                        "wp_path_id": "42",
                        "add_time": 1760000000,
                    }
                ],
            }
            for page in (1, 2)
        ]
    )
    row = asyncio.run(
        drive.offline_task_status("2", original_target="42", submitted_at="1760000000")
    )
    assert row["found"] and row["state"] == state


@pytest.mark.parametrize(
    ("binding_kind", "expected_state"),
    [
        ("isolated", "verified"), ("legacy", "not_found"), ("different_drive", "not_found"),
        ("bound_after_submit", "not_found"),
    ],
)
def test_share_without_provider_ack_requires_its_own_frozen_batch(binding_kind, expected_state):
    from app.application.acquisition import batch_path, observe

    root = "/temp/work"
    path = batch_path(root, "attempt") if binding_kind != "legacy" else root
    transfer = {
        "id": "attempt",
        "target_dir": root,
        "drive_id": "fixture-v6",
        "provider_target_cid": "42",
        "submitted_at": "2026-12-17T00:00:00Z",
        "submit_result": {"result": {"type": "share", "share_code": "synthetic"}},
    }
    binding = {"path": path, "cid": "42", "expected_json": '[["video.mkv",10]]'}
    if binding_kind != "legacy":
        binding.update(
            transfer_id="attempt",
            work_root=root,
            created_at=("2026-12-17T00:01:00+00:00" if binding_kind == "bound_after_submit"
                        else "2026-12-16T23:59:00+00:00"),
            drive_id="different" if binding_kind == "different_drive" else "fixture-v6",
        )
    drive = client()
    drive.share_receive_status = AsyncMock(return_value={"state": "not_found"})
    drive.list_bound_directory = AsyncMock(return_value=[
        CloudFile(
            "1", "video.mkv", path + "/video.mkv", 10, False, pickcode="p", parent_id="42",
        ),
    ])
    state, files, due = asyncio.run(observe(drive, transfer, binding))
    assert due is None
    assert state == expected_state
    assert bool(files) == (expected_state == "verified")
    assert drive.list_bound_directory.await_count == (1 if files else 0)


@pytest.mark.parametrize(
    ("transfer_state", "task_state", "failed_because", "sent", "accepted", "expected"),
    [
        ("pending", "pending_transfer", None, False, False, "pending"),
        ("pending", "failed", "identity_prior_acquisition_requires_reconciliation",
         False, False, "prior_result_unverified"),
        ("submitting", "pending_transfer", None, True, False, "submitting"),
        ("submitting", "failed", None, True, False, "submission_unknown"),
        ("transferring", "transferring", None, True, True, "submitted"),
        ("transferring", "transferring", None, True, "id_only", "submission_unknown"),
        ("failed", "failed", None, True, False, "failed"),
    ],
)
def test_task_details_do_not_claim_local_submission_was_accepted(
    transfer_state, task_state, failed_because, sent, accepted, expected,
):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from app.job_center.media_projection import MediaJobProjection

    transfer = {
        "state": transfer_state,
        "receive_phase": "submitted",
        "submitted_at": "2026-12-17T00:00:00+00:00" if sent else None,
        "provider_receive_id": "synthetic-receipt" if accepted else None,
        "submit_result": {"result": {"accepted": True}} if accepted is True else None,
    }
    store = SimpleNamespace(get_transfer=lambda _: transfer, selected_candidate=lambda _: None)
    with closing(sqlite3.connect(":memory:")) as conn:
        projection = MediaJobProjection(conn, store)
        summary = projection._transfer_summary({
            "id": "task", "transfer_job_id": "attempt", "state": task_state,
            "failure_code": failed_because,
        })
    assert summary["transferState"] == expected
    assert not summary["canResubmit"]


@pytest.mark.parametrize("payload", [
    {"state": True}, {"state": True, "data": "bad"}, {"state": True, "data": [None]},
    {"state": True, "count": 2, "data": []},
    {"state": True, "data": {"count": 1, "list": []}},
    {"state": True, "offset": 20, "data": []},
    {"state": True, "data": [{"share_code": "other"}] * 1150},
])
def test_partial_history_cannot_authorize_file_only_fallback(payload):
    drive = client(payload)
    result = asyncio.run(drive.share_receive_status(
        "current", "42", submitted_at="2026-12-17T00:00:00Z", exact_request=True,
    ))
    assert result["state"] == "unknown"


@pytest.mark.parametrize("ref", [
    {"id": "different"}, {"id": "actual", "size": 11},
    {"id": "actual", "pickcode": "another"}, {"id": "actual", "name": "other.mkv"},
])
@pytest.mark.parametrize("source", ["submit", "history"])
def test_same_name_and_size_cannot_override_conflicting_receipt(source, ref):
    from app.application.acquisition import observe

    drive = client()
    result = {"type": "share", "share_code": "current", "provider_receive_id": "request"}
    row = {"state": "completed", "providerReceiveId": "request", "found": True}
    if source == "submit":
        result["provider_file_refs"] = [ref]
    else:
        row["providerFileRefs"] = [ref]
    drive.share_receive_status = AsyncMock(return_value=row)
    drive.list_bound_directory = AsyncMock(return_value=[
        CloudFile("actual", "video.mkv", "/batch/video.mkv", 10, False, pickcode="p", parent_id="42")
    ])
    transfer = {"id": "transfer", "submitted_at": "2026-12-17T00:00:00Z", "submit_result": {"result": result}}
    binding = {"path": "/batch", "cid": "42", "expected_json": '[["video.mkv",10]]'}
    assert asyncio.run(observe(drive, transfer, binding)) == ("conflict", [], None)


def test_receipt_id_with_name_is_not_a_file_or_terminal_state():
    drive = client({"state": True, "data": [{"id": "r1", "name": "pack", "share_code": "s"}]})
    result = asyncio.run(drive.share_receive_status("s", "42", provider_receive_id="r1"))
    assert result["state"] != "completed"
    assert not result.get("providerFileRefs")


@pytest.mark.parametrize(("record", "bound"), [
    ({"id": "current", "receive_id": "old", "share_code": "s", "status": "done"}, "current"),
    ({"id": "current", "data": {"receiveId": "old"}, "status": "done"}, "current"),
    ({"id": "current", "share_code": "s", "data": {"shareCode": "other"}}, None),
    ({"id": "unidentified", "status": "pending"}, None),
    ({"unexpected": True}, None),
])
def test_inconsistent_history_cannot_prove_completion_or_absence(record, bound):
    drive = client({"state": True, "data": [record]})
    result = asyncio.run(drive.share_receive_status(
        "s", "42", submitted_at="2026-12-17T00:00:00Z", provider_receive_id=bound,
    ))
    assert result["state"] == "unknown"

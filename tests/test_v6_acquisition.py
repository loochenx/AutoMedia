import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.pan115 import Pan115Client, Pan115DirectoryError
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

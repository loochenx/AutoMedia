"""Receipts may annotate current inventory, never substitute for it."""

from contextlib import nullcontext
import sqlite3
from types import SimpleNamespace

from app.application.subscription_deliveries import attach_delivery_evidence, current_episode_deliveries


def test_current_receipts_require_same_scope_version_and_verified_file():
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE pipeline_task(
                id, subscription_id, tmdb_id, media_kind, season, episode, state,
                asset_delivery_status, delivery_receipt_id);
            CREATE TABLE asset_delivery_receipt(
                id, task_id, transfer_job_id, verified_at, change_seq, committed_at,
                asset_id, asset_version_id, path, expected_sha256, root_id, binding_version);
        """)
        files = []
        for number in range(1, 11):
            files.append({
                "season": 1, "episode": number, "id": f"asset-{number}",
                "version_id": f"v-{number}", "path": f"s/{number}.strm",
                "sha256": f"hash-{number}", "ownership": "external" if number == 7 else "managed",
            })
            task_id = f"task-{number}"
            conn.execute("INSERT INTO pipeline_task VALUES (?,?,32,'tv',1,?,?,?,?)", (
                task_id, "other" if number == 4 else "sub", number,
                "awaiting_delivery" if number == 9 else "completed", "delivered",
                "other-receipt" if number == 10 else f"receipt-{number}",
            ))
            conn.execute("INSERT INTO asset_delivery_receipt VALUES (?,?,?,?,?,1,?,?,?,?,?,?)", (
                f"receipt-{number}", task_id, "source-transfer", "date", 15 if number == 8 else 3,
                f"asset-{number}", "superseded" if number == 3 else f"v-{number}",
                f"s/{number}.strm", "other-content" if number == 5 else f"hash-{number}",
                "root", 1 if number == 6 else 2,
            ))
        root = {"id": "root", "binding_version": 2, "change_seq": 5}
        library = SimpleNamespace(
            catalog=SimpleNamespace(snapshot=nullcontext),
            verified_media_snapshot=lambda kind, tmdb: (root, files),
        )
        changes = conn.total_changes
        present, receipts = current_episode_deliveries(conn, library, "sub", 32)
        assert present == {(1, n) for n in range(1, 11)}  # independent of attribution
        assert set(receipts) == {(1, 1), (1, 2)}
        rows = {key: {"inventoryState": "present"} for key in present}
        rows[(1, 47)] = {"inventoryState": "missing"}
        assert attach_delivery_evidence(rows, receipts) == [{
            "episodes": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}],
        }]
        assert rows[(1, 1)]["deliveryReceipt"] == {"receiptId": "receipt-1", "verifiedAt": "date"}
        assert rows[(1, 47)] == {"inventoryState": "missing"}
        assert conn.total_changes == changes


def test_single_receipt_and_out_of_scope_receipt_do_not_make_a_batch():
    rows = {(1, 2): {"inventoryState": "present"}, (1, 3): {"inventoryState": "unknown"}}
    receipts = {
        (1, n): {"transfer": "same", "receiptId": str(n), "verifiedAt": "date"} for n in (1, 2, 3)
    }
    assert attach_delivery_evidence(rows, receipts) == []
    assert rows[(1, 2)]["deliveryReceipt"]["receiptId"] == "2"
    assert "deliveryReceipt" not in rows[(1, 3)]

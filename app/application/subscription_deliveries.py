"""Read per-episode delivery evidence without inferring a transfer or player result."""

import sqlite3

from app.services.library_inventory import FilesystemLibrary


def current_episode_deliveries(
    conn: sqlite3.Connection, library: FilesystemLibrary, subscription_id: str, tmdb_id: int,
) -> tuple[set[tuple[int, int]], dict[tuple[int, int], dict]]:
    # Presence and receipt attribution must agree in the same inventory snapshot.
    with library.catalog.snapshot():
        root, files = library.verified_media_snapshot("tv", tmdb_id)
        present = {(f["season"], f["episode"]) for f in files}
        if not present:
            return present, {}
        verified = {
            (f["season"], f["episode"], f["id"], f["version_id"], f["path"], f["sha256"])
            for f in files if f["ownership"] == "managed"
        }
        receipts: dict[tuple[int, int], dict] = {}
        for row in conn.execute(
            """SELECT t.season,t.episode,d.id,d.transfer_job_id,d.verified_at,d.change_seq,
                      d.asset_id,d.asset_version_id,d.path,d.expected_sha256
                 FROM pipeline_task t JOIN asset_delivery_receipt d
                   ON d.id=t.delivery_receipt_id AND d.task_id=t.id
                WHERE t.subscription_id=? AND t.tmdb_id=? AND t.media_kind='tv'
                  AND t.state='completed' AND t.asset_delivery_status='delivered'
                  AND d.root_id=? AND d.binding_version=? AND d.change_seq<=?
                ORDER BY d.change_seq DESC,d.committed_at DESC,d.id DESC""",
            (subscription_id, tmdb_id, root["id"], root["binding_version"], root["change_seq"]),
        ):
            key = (row["season"], row["episode"])
            proof = (*key, row["asset_id"], row["asset_version_id"], row["path"], row["expected_sha256"])
            if key not in receipts and proof in verified:
                receipts[key] = {
                    "receiptId": row["id"],
                    "verifiedAt": row["verified_at"],
                    "transfer": row["transfer_job_id"],
                }
        return present, receipts


def attach_delivery_evidence(episodes: dict, receipts: dict) -> list[dict]:
    """Return non-sensitive batch summaries and annotate already scoped episodes."""
    groups: dict[str, list[dict]] = {}
    for (season, episode), row in sorted(episodes.items()):
        ticket = receipts.get((season, episode))
        if ticket is None or row["inventoryState"] != "present":
            continue
        row["deliveryReceipt"] = {key: ticket[key] for key in ("receiptId", "verifiedAt")}
        groups.setdefault(ticket["transfer"], []).append({"season": season, "episode": episode})
    return [
        {"episodes": group} for group in groups.values() if len(group) > 1
    ]

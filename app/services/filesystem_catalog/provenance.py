"""Batch real evidence for asset versions; never infer a completed task."""

import sqlite3


def version_provenance(conn: sqlite3.Connection, version_ids: list[str]) -> dict[str, list[dict]]:
    ids = list(dict.fromkeys(version_ids))
    result: dict[str, list[dict]] = {key: [] for key in ids}
    if not ids:
        return result
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    placeholders = ",".join("?" for _ in ids)
    if "asset_delivery_receipt" in tables:
        for row in conn.execute(
            f"""SELECT asset_version_id,id,task_id,committed_at FROM asset_delivery_receipt
                WHERE asset_version_id IN ({placeholders}) ORDER BY committed_at DESC,id DESC""", ids,
        ):
            result[row["asset_version_id"]].append({
                "kind": "subscription_delivery", "record_id": row["id"],
                "task_id": row["task_id"], "observed_at": row["committed_at"],
            })
    if "local_mutation_intent" in tables and "job_run" in tables:
        for row in conn.execute(
            f"""SELECT v.id AS version_id,m.id,m.owner_id,m.updated_at
                FROM asset_version v JOIN media_asset a ON a.id=v.asset_id
                JOIN local_mutation_intent m ON m.root_id=a.root_id AND m.path=a.path
                    AND m.expected_sha256=json_extract(v.observation_json,'$.sha256')
                JOIN asset_scan scan ON scan.id=v.scan_id AND scan.binding_version=m.binding_version
                JOIN job_run j ON j.id=m.owner_id AND j.kind='temp_import_apply'
                WHERE v.id IN ({placeholders}) AND m.state='applied' AND m.operation='write'
                ORDER BY m.updated_at DESC,m.id DESC""", ids,
        ):
            result[row["version_id"]].append({
                "kind": "manual_import", "record_id": row["id"],
                "job_id": row["owner_id"], "observed_at": row["updated_at"],
            })
    # A delivery registration is not a complete directory observation.
    for row in conn.execute(
        f"""SELECT v.id AS version_id,s.id,s.finished_at FROM asset_version v
            JOIN asset_scan s ON s.id=v.scan_id
            WHERE v.id IN ({placeholders}) AND s.status='published'
            ORDER BY s.finished_at DESC,s.id DESC""", ids,
    ):
        result[row["version_id"]].append({
            "kind": "local_scan", "record_id": row["id"], "observed_at": row["finished_at"],
        })
    return result

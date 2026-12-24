"""Symmetric transactional ownership checks for legacy and batch replacement."""

from datetime import datetime, timezone


# Both read projections and transactional admission address the very same
# reservations. An unresolved original operation is not a free asset simply
# because its automatic checks stopped.
def reservation_predicate(alias=""):
    prefix = f"{alias}." if alias else ""
    return (
        f"({prefix}state IN ('queued','running','waiting','review') OR "
        f"{prefix}reason IN ('original_request_unconfirmed','original_receipt_unconfirmed'))"
    )


def reserved_members(conn, asset_id, candidate_id=None, *, exclude_member_id=None):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wash_member'"
    ).fetchone():
        return []
    fields = {r[1] for r in conn.execute("PRAGMA table_info(wash_member)")}
    actual = (
        "COALESCE(candidate_file_id,json_extract(execution_json,'$.source.file.id'),json_extract(execution_json,'$.received.file.id'))"
        if "execution_json" in fields
        else "candidate_file_id"
    )
    return conn.execute(
        f"""SELECT *,{actual} AS exact_candidate FROM wash_member
        WHERE {reservation_predicate()} AND id IS NOT ? AND
          (asset_id=? OR (? IS NOT NULL AND {actual}=?))""",
        (exclude_member_id, asset_id, candidate_id, candidate_id),
    ).fetchall()


def legacy_busy(conn, asset_id, candidate=None):
    candidate = candidate or {}
    return bool(
        conn.execute(
            """SELECT 1 FROM upgrade_item i WHERE i.asset_id=? AND i.state IN ('authorized','executing','uncertain')
        UNION ALL
        SELECT 1 FROM organize_plan p WHERE p.target=? AND p.state IN ('authorized','executing','uncertain')
        UNION ALL
        SELECT 1 FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
        JOIN upgrade_item i ON i.id=COALESCE(m.item_id,a.item_id)
        WHERE i.asset_id=? AND a.state IN ('authorized','observe_only')
        UNION ALL
        SELECT 1 FROM pipeline_task t WHERE t.cloud_drive_id=? AND t.cloud_file_id=?
        AND t.state NOT IN ('completed','cancelled')
        LIMIT 1""",
            (asset_id, asset_id, asset_id, candidate.get("drive_id"), candidate.get("fid")),
        ).fetchone()
    )


def conflict_reason(conn, asset_id, candidate=None):
    rows = reserved_members(conn, asset_id, (candidate or {}).get("id"))
    for reason in ("original_request_unconfirmed", "original_receipt_unconfirmed"):
        if any(r["reason"] == reason for r in rows):
            return reason
    if rows or legacy_busy(conn, asset_id, candidate):
        return "active_batch"
    return None


def active_conflict(conn, asset_id, candidate=None):
    return conflict_reason(conn, asset_id, candidate) is not None


def require_asset_unreserved(
    conn,
    asset_id,
    version_id,
    *,
    candidate_id=None,
    owner_member_id=None,
    owner_batch_id=None,
    owner_lease=None,
):
    if not conn.in_transaction:
        raise ValueError("版本保留需要独立写事务")
    rows = reserved_members(conn, asset_id, candidate_id)
    for row in rows:
        if (
            owner_member_id
            and owner_batch_id
            and owner_lease
            and "lease_token" in row.keys()
            and row["id"] == owner_member_id
            and row["batch_id"] == owner_batch_id
            and row["lease_token"] == owner_lease
            and row["state"] == "running"
            and row["asset_id"] == asset_id
            and row["version_id"] == version_id
            and row["exact_candidate"] == candidate_id
            and row["lease_until"]
            and row["lease_until"] > datetime.now(timezone.utc).isoformat()
        ):
            continue
        raise ValueError("本集已有换版任务，不能重复操作")

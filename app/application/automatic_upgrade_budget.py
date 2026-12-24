"""Readiness and quota gate for the automatic acquisition adapter.

Reserving budget does not submit a request or grant replacement rights.
A scheduler that cannot identify an exact safe source must not call this.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
from uuid import uuid4

from app.application import upgrades
from app.application.verified_media_specs import existing_inspection, verified_compare
from app.repositories import write_transaction


def require_enabled() -> None:
    if (
        os.getenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION") != "1"
        or os.getenv("AUTOMEDIA_ENABLE_VERIFIED_115_WRITES") != "1"
        or os.getenv("AUTOMEDIA_PAUSE_UPGRADES") == "1"
        or os.getenv("AUTOMEDIA_PAUSE_ACQUISITION") == "1"
    ):
        raise ValueError("自动获取未启用")



def reserve(conn: sqlite3.Connection, item_id: str, source_hash: str, now: datetime) -> str:
    require_enabled()
    if not re.fullmatch(r"[0-9a-f]{64}", source_hash) or now.tzinfo is None:
        raise ValueError("来源指纹或时间无效")
    with write_transaction(conn):
        row = conn.execute(
            """SELECT u.id AS rule_id,u.version,u.policy_json,a.current_version_id,v.observation_json,
                      f.id AS file_id,f.ownership,f.drive_id
               FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
               JOIN upgrade_rule u ON u.id=r.rule_id AND u.version=r.rule_version AND u.root_id=r.root_id
               JOIN media_asset a ON a.id=i.asset_id AND a.current_version_id=i.version_id
               JOIN asset_version v ON v.id=i.version_id
               JOIN asset_root root ON root.id=r.root_id AND root.id=a.root_id
               JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.kind='asset' AND ref.active=1
               JOIN cloud_file f ON f.id=ref.file_id
               WHERE i.id=? AND u.enabled=1 AND u.deleted_at IS NULL
                 AND r.state='preview' AND a.state='present' AND root.health='healthy'
                 AND json_extract(v.observation_json,'$.status')='verified'""",
            (item_id,),
        ).fetchall()
        if len(row) != 1 or row[0]["ownership"] != "system":
            raise ValueError("规则、资产或文件归属已变化")
        current = row[0]
        from app.application.manual_wash_acquisition import assert_permission_owner
        assert_permission_owner(conn, [dict(item_id=item_id, drive_id=current["drive_id"], share_hash=source_hash)])
        if conn.execute(
            """SELECT 1 FROM pipeline_task WHERE state IN ('pending_transfer','transferring')
               AND (cloud_drive_id=? OR cloud_drive_id IS NULL)
               AND (next_run_at IS NULL OR next_run_at<=?) LIMIT 1""",
            (current["drive_id"], now.astimezone(timezone.utc).isoformat()),
        ).fetchone():
            raise ValueError("订阅获取优先，尚未预留自动获取")
        policy = upgrades.Policy.model_validate_json(current["policy_json"])
        identity = json.loads(current["observation_json"])["identity"]
        if not policy.autoAcquire or not policy.matches(identity):
            raise ValueError("规则未授权自动获取")
        old = existing_inspection(conn, current["file_id"])
        if not old or old.conflicts or None in (old.resolution, old.dynamic, old.depth):
            raise ValueError("在库规格未核验")
        if verified_compare(policy, old, old) == "satisfied":
            raise ValueError("现有版本已达标")
        for file in conn.execute(
            """SELECT f.id FROM cloud_file f WHERE f.identity_json=? AND f.drive_id=?
               AND f.state='candidate' AND f.ownership='system'
               AND NOT EXISTS(SELECT 1 FROM cloud_file_reference r WHERE r.file_id=f.id AND active=1)""",
            (json.dumps(identity, sort_keys=True), current["drive_id"]),
        ):
            prior = existing_inspection(conn, file["id"])
            if prior and verified_compare(policy, old, prior) == "upgrade":
                raise ValueError("已有核验候选，请先复用")
        if conn.execute(
            """SELECT 1 FROM transfer_job WHERE drive_id=? AND COALESCE(share_hash,url_hash)=?
               AND (submitted_at IS NOT NULL OR state NOT IN ('failed','cancelled')) LIMIT 1""",
            (current["drive_id"], source_hash),
        ).fetchone():
            raise ValueError("同一来源已有请求，禁止重复获取")
        start = (now.astimezone(timezone.utc) - timedelta(days=1)).isoformat()
        work = f"{policy.kind}:{policy.tmdbId}"
        budgets = conn.execute(
            """SELECT COUNT(*) AS total, SUM(CASE WHEN work_key=? THEN 1 ELSE 0 END) AS work
               FROM automatic_upgrade_budget WHERE reserved_at>?""",
            (work, start),
        ).fetchone()
        if budgets["total"] >= 3 or budgets["work"]:
            raise ValueError("已达自动获取预算")
        if conn.execute(
            """SELECT 1 FROM automatic_upgrade_budget WHERE rule_id=? AND rule_version=?
               AND asset_version_id=? AND source_sha256=?""",
            (current["rule_id"], current["version"], current["current_version_id"], source_hash),
        ).fetchone():
            raise ValueError("相同规则和资产已尝试此来源")
        key = str(uuid4())
        conn.execute(
            "INSERT INTO automatic_upgrade_budget VALUES(?,?,?,?,?,?,?,?)",
            (
                key,
                item_id,
                current["rule_id"],
                current["version"],
                current["current_version_id"],
                work,
                source_hash,
                now.astimezone(timezone.utc).isoformat(),
            ),
        )
        return key



def validate_reservation(conn: sqlite3.Connection, key: str, scope: dict, *, now: datetime) -> None:
    """Revalidate a reserved budget token before any automatic provider write."""
    require_enabled()
    row = conn.execute(
        """SELECT b.*,u.policy_json,r.policy_json AS frozen_policy,f.id AS file_id,f.ownership
           FROM automatic_upgrade_budget b JOIN upgrade_item anchor ON anchor.id=b.item_id
           JOIN upgrade_item i ON i.run_id=anchor.run_id
           JOIN upgrade_run r ON r.id=i.run_id AND r.rule_id=b.rule_id AND r.rule_version=b.rule_version
           JOIN upgrade_rule u ON u.id=b.rule_id AND u.version=b.rule_version AND u.root_id=r.root_id
           JOIN media_asset a ON a.id=i.asset_id AND a.current_version_id=i.version_id AND a.root_id=r.root_id
           JOIN asset_root root ON root.id=r.root_id AND root.health='healthy'
           JOIN cloud_file_reference ref ON ref.owner=i.version_id AND ref.kind='asset' AND ref.active=1
           JOIN cloud_file f ON f.id=ref.file_id AND f.drive_id=?
           WHERE b.id=? AND b.item_id=? AND b.asset_version_id=anchor.version_id
           AND i.id=? AND i.version_id=? AND b.source_sha256=?
           AND r.state='preview' AND a.state='present' AND u.enabled=1 AND u.deleted_at IS NULL""",
        (scope["drive_id"], key, scope.get("budget_anchor", scope["item_id"]),
         scope["item_id"], scope["version_id"], scope["share_hash"]),
    ).fetchall()
    if len(row) != 1 or row[0]["ownership"] != "system":
        raise ValueError("自动获取授权已变化")
    persisted = row[0]
    reserved = datetime.fromisoformat(persisted["reserved_at"])
    if now < reserved or now - reserved > timedelta(minutes=30):
        raise ValueError("自动获取授权已过期")
    policy = upgrades.Policy.model_validate_json(persisted["policy_json"])
    old = existing_inspection(conn, persisted["file_id"])
    if (
        not policy.autoAcquire or policy != upgrades.Policy.model_validate_json(persisted["frozen_policy"])
        or not policy.matches(scope["identity"]) or not old or old.conflicts
        or None in (old.resolution, old.dynamic, old.depth)
        or verified_compare(policy, old, old) == "satisfied"
    ):
        raise ValueError("自动获取规则或在库规格已变化")
    selected = scope.get("file")
    if selected is not None and (
        not 0 < selected["size"]
        or (policy.maxBytes is not None and selected["size"] > policy.maxBytes)
        or any(term.casefold() in selected["name"].casefold() for term in policy.exclude)
    ):
        raise ValueError("实际文件不符合获取范围")
    if conn.execute(
        """SELECT 1 FROM pipeline_task WHERE state IN ('pending_transfer','transferring')
           AND (cloud_drive_id=? OR cloud_drive_id IS NULL)
           AND (next_run_at IS NULL OR next_run_at<=?) LIMIT 1""",
        (scope["drive_id"], now.isoformat()),
    ).fetchone():
        raise ValueError("订阅获取优先")
    candidates = conn.execute(
        """SELECT id FROM cloud_file WHERE drive_id=? AND state='candidate' AND ownership='system'
           AND identity_json=? ORDER BY id LIMIT 31""",
        (scope["drive_id"], json.dumps(scope["identity"], sort_keys=True)),
    ).fetchall()
    if len(candidates) >= 31:
        raise ValueError("本地候选过多，需先人工核对")
    for candidate in candidates:
        evidence = existing_inspection(conn, candidate["id"])
        if evidence and verified_compare(policy, old, evidence) == "upgrade":
            raise ValueError("已有核验候选，请先复用")

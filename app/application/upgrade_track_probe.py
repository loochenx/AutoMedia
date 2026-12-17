"""Authorized, idempotent, read-only inspection of pinned wash versions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import sqlite3
from typing import Any, Callable

from app.application.account_media_probe import configured_hosts, inspect_cloud_file
from app.application.verified_media_specs import current_fingerprint, existing_inspection
from app.application.upgrades import Policy, _cloud_fact
from app.repositories import write_transaction
from app.job_center.store import JobStore


def enabled() -> bool:
    return (
        os.getenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
        and bool(configured_hosts())
    )


def snapshot(
    conn: sqlite3.Connection,
    root: str,
    run: str,
    item: str,
    version: int,
    candidate: str | None,
    *, automatic: bool = False,
) -> dict:
    row = conn.execute(
        """SELECT i.id,a.current_version_id,a.state,f.id AS current_id,i.file_id AS suggested,
                  f.drive_id,f.ownership,v.observation_json,b.health,r.rule_id,r.rule_version,r.policy_json
           FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id AND r.root_id=?
           JOIN media_asset a ON a.id=i.asset_id AND a.root_id=r.root_id AND a.current_version_id=i.version_id
           JOIN asset_version v ON v.id=i.version_id
           JOIN asset_root b ON b.id=r.root_id
           JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.active=1 AND ref.kind='asset'
           JOIN cloud_file f ON f.id=ref.file_id AND f.state='delivered'
           WHERE r.id=? AND r.version=? AND r.state='preview' AND i.id=? AND a.state='present'
             AND json_extract(v.observation_json,'$.status')='verified'""",
        (root, run, version, item),
    ).fetchall()
    if len(row) != 1:
        raise ValueError("原版或预览已变化，请重新预览")
    current = row[0]
    files = [current["current_id"]]
    rule_scope = {}
    if automatic:
        if not automatic_enabled() or current["health"] != "healthy" or current["ownership"] != "system":
            raise ValueError("未授权自动核验")
        rule = conn.execute(
            """SELECT id,version,policy_json FROM upgrade_rule WHERE id=? AND version=? AND root_id=?
               AND enabled=1 AND deleted_at IS NULL""",
            (current["rule_id"], current["rule_version"], root),
        ).fetchone()
        if not rule:
            raise ValueError("自动核验规则已变化")
        policy = Policy.model_validate_json(rule["policy_json"])
        identity = json.loads(current["observation_json"])["identity"]
        if (
            not (policy.autoAcquire or policy.autoReplace) or not policy.matches(identity)
            or policy != Policy.model_validate_json(current["policy_json"])
        ):
            raise ValueError("自动核验规则已变化")
        if candidate:
            fact = _cloud_fact(conn, candidate)
            if (
                candidate != current["suggested"] or not fact or fact["state"] != "candidate"
                or fact["ownership"] != "system" or fact["drive_id"] != current["drive_id"]
                or json.loads(fact["identity_json"] or "null") != identity
                or conn.execute(
                    "SELECT 1 FROM cloud_file_reference WHERE file_id=? AND active=1", (candidate,),
                ).fetchone()
            ):
                raise ValueError("自动核验候选已变化")
            files.append(candidate)
        rule_scope = {
            "rule": rule["id"], "ruleVersion": rule["version"],
            "work": f"{policy.kind}:{policy.tmdbId}",
        }
    elif candidate:
        allowed = conn.execute(
            """SELECT o.candidate_json FROM upgrade_preview_option o JOIN cloud_file f ON f.id=o.file_id
               WHERE o.item_id=? AND o.file_id=? AND f.state='candidate'""",
            (item, candidate),
        ).fetchone()
        if not allowed:
            raise ValueError("仅可核验这次预览的候选版本")
        if json.loads(allowed["candidate_json"]).get("file") != _cloud_fact(conn, candidate):
            raise ValueError("候选文件已变化，请重新预览")
        files.append(candidate)
    fingerprints = [current_fingerprint(conn, f) for f in files]
    if not all(fingerprints):
        raise ValueError("文件身份未核实，不能读取规格")
    return dict(
        root=root,
        run=run,
        item=item,
        version=version,
        candidate=candidate,
        files=files,
        fingerprints=fingerprints,
        **rule_scope,
    )


def enqueue(
    conn: sqlite3.Connection, root: str, run: str, item: str, version: int, candidate: str | None
) -> dict:
    if not enabled() or not conn.in_transaction:
        raise ValueError("未开启实际规格核验")
    frozen = snapshot(conn, root, run, item, version, candidate)
    key = sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
    jobs = JobStore(conn)
    previous = jobs.recent_for_target("upgrade_track_probe", key, limit=1)
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    if (
        previous
        and previous[0]["created_at"] > cutoff
        and previous[0]["state"] in {"failed", "succeeded"}
    ):
        return {"jobId": "job:" + previous[0]["id"], "deduplicated": True}
    accepted = jobs.enqueue(
        module="resources",
        kind="upgrade_track_probe",
        title="核验视频轨道",
        source="manual",
        target_type="upgrade_track_scope",
        target_id=key,
        mode="header_only",
        priority=55,
        metadata={"trackScope": frozen},
        progress_total=len(frozen["files"]),
        progress_unit="个文件",
        commit=False,
    )
    return {"jobId": "job:" + accepted["job"]["id"], "deduplicated": accepted["deduplicated"]}


def automatic_enabled() -> bool:
    return enabled() and os.getenv("AUTOMEDIA_ENABLE_AUTO_TRACK_PROBES") == "1"


def enqueue_automatic(conn: sqlite3.Connection, root: str, now: datetime) -> bool:
    """Queue bounded header reads for one rule, never acquisition or replacement."""
    if not root or not automatic_enabled():
        return False
    recent = (now - timedelta(minutes=30)).isoformat()
    with write_transaction(conn):
        if conn.execute(
            """SELECT 1 FROM job_run WHERE kind='upgrade_track_probe' AND source='auto'
               AND (created_at>? OR state IN ('queued','running','waiting_retry')) LIMIT 1""",
            (recent,),
        ).fetchone():
            return False
        rows = conn.execute(
            """SELECT r.id,r.version,i.id AS item,i.file_id,ref.file_id AS current_id FROM upgrade_item i
               JOIN upgrade_run r ON r.id=i.run_id JOIN upgrade_rule u ON u.id=r.rule_id AND u.version=r.rule_version
               JOIN media_asset a ON a.id=i.asset_id AND a.current_version_id=i.version_id
               JOIN cloud_file_reference ref ON ref.owner=i.version_id AND ref.kind='asset' AND ref.active=1
               WHERE r.root_id=? AND r.state='preview' AND u.enabled=1 AND u.deleted_at IS NULL
               AND i.state IN ('review','search')
               AND (json_extract(u.policy_json,'$.autoAcquire')=1 OR json_extract(u.policy_json,'$.autoReplace')=1)
               ORDER BY r.created_at,i.asset_id LIMIT 32""", (root,),
        ).fetchall()
        for row in rows:
            if all(existing_inspection(conn, file) for file in (row["current_id"], row["file_id"]) if file):
                continue
            try:
                frozen = snapshot(conn, root, row["id"], row["item"], row["version"], row["file_id"], automatic=True)
            except ValueError:
                continue
            key = sha256(json.dumps([frozen["work"],frozen["fingerprints"]]).encode()).hexdigest()
            jobs = JobStore(conn)
            previous = jobs.recent_for_target("upgrade_track_probe", key, limit=1)
            if previous and previous[0]["created_at"] > (now - timedelta(days=1)).isoformat():
                continue
            jobs.enqueue(
                module="resources", kind="upgrade_track_probe", title="自动核验视频轨道",
                source="auto", target_type="upgrade_track_scope", target_id=key, mode="header_only",
                priority=35, metadata={"trackScope": frozen}, progress_total=len(frozen["files"]),
                progress_unit="个文件", commit=False,
            )
            return True
    return False


async def execute(engine: Any, job: dict, checkpoint: Callable[[], None]) -> None:
    conn = engine.conn
    frozen = json.loads(job["metadata_json"] or "{}").get("trackScope") or {}
    if not enabled():
        raise ValueError("实际规格核验已暂停")

    automatic = "rule" in frozen

    def unchanged():
        checkpoint()
        if (
            not enabled()
            or snapshot(
                conn,
                frozen["root"],
                frozen["run"],
                frozen["item"],
                frozen["version"],
                frozen["candidate"],
                automatic=automatic,
            )
            != frozen
        ):
            raise ValueError("预览或文件已变化，停止核验")

    for file in frozen["files"]:
        unchanged()
        tracks = await (
            inspect_cloud_file(engine, file, checkpoint=unchanged) if automatic
            else inspect_cloud_file(engine, file)
        )
        unchanged()
        if tracks is None or tracks.conflicts or not any(tracks.as_values().values()):
            raise ValueError("未取得可信轨道证据，原版未修改")

    if automatic:
        with write_transaction(conn):
            unchanged()
            conn.execute(
                """UPDATE upgrade_rule SET next_at=MIN(next_at,?) WHERE id=? AND version=? AND enabled=1""",
                (datetime.now(timezone.utc).isoformat(), frozen["rule"], frozen["ruleVersion"]),
            )

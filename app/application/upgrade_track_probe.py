"""Authorized, idempotent, read-only inspection of pinned wash versions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import sqlite3
from typing import Any, Callable

from app.application.account_media_probe import configured_hosts, inspect_cloud_file
from app.application.verified_media_specs import current_fingerprint
from app.application.upgrades import _cloud_fact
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
) -> dict:
    row = conn.execute(
        """SELECT i.id,a.current_version_id,a.state,f.id AS current_id
           FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id AND r.root_id=?
           JOIN media_asset a ON a.id=i.asset_id AND a.root_id=r.root_id AND a.current_version_id=i.version_id
           JOIN asset_version v ON v.id=i.version_id
           JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.active=1 AND ref.kind='asset'
           JOIN cloud_file f ON f.id=ref.file_id AND f.state='delivered'
           WHERE r.id=? AND r.version=? AND r.state='preview' AND i.id=? AND a.state='present'
             AND json_extract(v.observation_json,'$.status')='verified'""",
        (root, run, version, item),
    ).fetchall()
    if len(row) != 1:
        raise ValueError("原版或预览已变化，请重新预览")
    files = [row[0]["current_id"]]
    if candidate:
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


async def execute(engine: Any, job: dict, checkpoint: Callable[[], None]) -> None:
    conn = engine.conn
    frozen = json.loads(job["metadata_json"] or "{}").get("trackScope") or {}
    if not enabled():
        raise ValueError("实际规格核验已暂停")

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
            )
            != frozen
        ):
            raise ValueError("预览或文件已变化，停止核验")

    for file in frozen["files"]:
        unchanged()
        tracks = await inspect_cloud_file(engine, file)
        unchanged()
        if tracks is None or tracks.conflicts or not any(tracks.as_values().values()):
            raise ValueError("未取得可信轨道证据，原版未修改")

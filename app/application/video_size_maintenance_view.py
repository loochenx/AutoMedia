"""Read-only summary for opt-in original-video-size maintenance.

This module intentionally reads only the compact published evidence and the
filesystem catalog.  It never opens a media root, contacts a cloud drive, or
creates a report as part of rendering an asset page.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from app.config import AppPaths
from app.db import CloudDriveRepo
from app.job_center.video_size_jobs import credential_digest
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.video_size_evidence import VideoSizeEvidenceError, validate_video_size_report
from app.services.video_size_publication import SizePublicationError, entry_validity, load_size_publication
from app.services.video_size_state import VideoSizeState


RENEW_BEFORE = timedelta(days=7)

_ERRORS = {
    "size_account_or_binding_changed": "账号或目录已变化，请核对后恢复",
    "size_maintenance_policy_changed": "维护策略已变化，请核对后恢复",
    "size_relay_confirmation_timeout": "大小保护未就绪，请查看作业",
    "size_publication_invalid": "大小证据不可用，请重新核验",
    "size_publication_unavailable": "大小证据不可用，请重新核验",
    "size_publication_digest_mismatch": "大小证据校验失败，请核对后恢复",
    "size_publication_changed": "大小证据已变化，请核对后恢复",
    "size_publication_projection_mismatch": "大小证据校验失败，请核对后恢复",
    "size_publication_times_invalid": "大小证据时间无效，请核对后恢复",
    "active_size_evidence_invalid": "大小证据不可用，请重新核验",
}


def _utc(value: datetime | None) -> datetime:
    now = value or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _error_message(code: object) -> str | None:
    if not code:
        return None
    return _ERRORS.get(str(code), "大小维护未完成，请查看作业")


def _latest_job(conn: sqlite3.Connection, root_id: str) -> dict | None:
    row = conn.execute(
        """SELECT id, state, failure_code FROM job_run
           WHERE kind='strm_video_size_maintain' AND target_id=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (root_id,),
    ).fetchone()
    return dict(row) if row else None


def _current_context(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        drive["id"]: credential_digest(drive)
        for drive in CloudDriveRepo(conn).fetch_all()
        if drive["kind"] == "pan115"
    }


def _present_observations(conn: sqlite3.Connection, root_id: str) -> dict[str, dict]:
    rows = conn.execute(
        """SELECT a.path, COALESCE(o.observation_json, v.observation_json) AS observation_json
           FROM media_asset a
           JOIN asset_version v ON v.id=a.current_version_id
           LEFT JOIN asset_scan_observation o ON o.scan_id=a.last_seen_scan_id AND o.path=a.path
           WHERE a.root_id=? AND a.state='present'""",
        (root_id,),
    )
    result: dict[str, dict] = {}
    for row in rows:
        try:
            observation = json.loads(row["observation_json"])
            if isinstance(observation, dict):
                result[row["path"]] = observation
        except (TypeError, ValueError):
            continue
    return result


def _matches(entry: dict, observation: dict) -> bool:
    return (
        entry.get("strm_sha256") == observation.get("sha256")
        and entry.get("strm_size_bytes") == observation.get("size")
        and entry.get("mtime") == observation.get("mtime_ns", -1) // 1_000_000_000
    )


def video_size_maintenance_summary(
    conn: sqlite3.Connection, root_id: str, *, now: datetime | None = None,
) -> dict:
    """Return a safe UI summary without extending evidence or touching media."""
    now = _utc(now)
    state_store = VideoSizeState(conn)
    policy = state_store.policy(root_id)
    root = CatalogQuery(conn).root(root_id, now=now)
    latest = state_store.latest(root_id)
    job = _latest_job(conn, root_id)
    base = {
        "enabled": bool(policy["enabled"]),
        "auto_publish": bool(policy["auto_publish"]),
        "state": "not_configured",
        "coverage_count": 0,
        "strm_count": 0,
        "pending_count": 0,
        "observed_at": None,
        "earliest_expires_at": None,
        "next_check_at": policy["next_check_at"],
        "last_error": _error_message(policy.get("last_error")),
        "last_job": {"job_id": job["id"], "state": job["state"]} if job else None,
        "publication": None,
    }
    if job and job.get("failure_code"):
        base["last_error"] = _error_message(job["failure_code"])

    active = AppPaths.ROOT / "video-size-evidence" / "active.json"
    # A dangling pointer is a broken publication, not a missing configuration.
    if not active.exists() and not active.is_symlink():
        if latest:
            base["publication"] = {
                "generation": latest["generation"], "state": latest["state"],
                "relay_confirmed_at": latest["confirmed_at"],
            }
            if latest["state"] == "failed":
                base["state"] = "failed"
                base["last_error"] = _error_message(latest.get("last_error"))
            elif latest["state"] in {"prepared", "switched"}:
                base["state"] = "publishing"
            elif latest["state"] == "verified":
                base["state"] = "pending"
        return base

    try:
        loaded = load_size_publication(active, "evidence")
        report = loaded.manifest
        validate_video_size_report(report)
        if report.get("root_id") != root_id:
            raise VideoSizeEvidenceError("size_account_or_binding_changed")
    except (SizePublicationError, VideoSizeEvidenceError) as exc:
        base["state"] = "failed"
        base["last_error"] = _error_message(str(exc))
        return base

    root_row = conn.execute("SELECT binding_version, path FROM asset_root WHERE id=?", (root_id,)).fetchone()
    if (
        root_row is None
        or report.get("binding_version") != root_row["binding_version"]
        or report.get("root") != root_row["path"]
        or report.get("account_context") != _current_context(conn)
    ):
        base["state"] = "failed"
        base["last_error"] = _error_message("size_account_or_binding_changed")
        return base

    try:
        validity = entry_validity(report, required=loaded.revision.generation is not None)
    except SizePublicationError as exc:
        base["state"] = "failed"
        base["last_error"] = _error_message(str(exc))
        return base

    observations = _present_observations(conn, root_id)
    entries = {entry["ref"]: entry for entry in report["entries"]}
    matching = {
        ref: entry for ref, entry in entries.items()
        if ref in observations and _matches(entry, observations[ref])
    }
    valid_refs = {ref for ref in matching if validity[ref][1] > now.timestamp()}
    expires = [validity[ref][1] for ref in matching]
    base.update(
        strm_count=len(observations),
        coverage_count=len(valid_refs),
        pending_count=max(0, len(observations) - len(valid_refs)),
        observed_at=report.get("observed_at"),
        earliest_expires_at=(datetime.fromtimestamp(min(expires), timezone.utc).isoformat() if expires else None),
    )

    current_publication = None
    if loaded.revision.generation:
        current_publication = state_store.publication(generation=loaded.revision.generation)
    if current_publication:
        base["publication"] = {
            "generation": current_publication["generation"],
            "state": current_publication["state"],
            "relay_confirmed_at": current_publication["confirmed_at"],
        }
        if current_publication.get("last_error"):
            base["last_error"] = _error_message(current_publication["last_error"])
    if any(validity[ref][1] <= now.timestamp() for ref in matching):
        base["state"] = "expired"
    elif current_publication and current_publication["state"] in {"prepared", "switched"}:
        base["state"] = "publishing"
    elif root["health"] != "healthy" or not root["is_fresh"]:
        base["state"] = "pending"
    elif any(validity[ref][1] <= (now + RENEW_BEFORE).timestamp() for ref in valid_refs):
        base["state"] = "expiring"
    elif latest and latest["state"] == "verified":
        base["state"] = "pending"
    elif base["pending_count"]:
        base["state"] = "pending"
    else:
        base["state"] = "valid"
    return base

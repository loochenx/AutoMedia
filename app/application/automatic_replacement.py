"""Fail-closed policy check for automatic reuse of an already acquired file."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os

from app.application import upgrades
from app.application.replacement import enabled as replacement_enabled, require, snapshot
from app.application.verified_media_specs import current_fingerprint, existing_inspection, verified_compare


def check(conn, item_id: str, *, executing: bool = False, intent_id: str | None = None) -> dict:
    """Return a pinned permit only. This does not schedule a job or change files."""
    require(
        replacement_enabled()
        and os.getenv("AUTOMEDIA_ENABLE_AUTO_REPLACE") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
    )
    row = require(conn.execute(
        """SELECT u.id AS rule_id,u.version,u.policy_json,r.policy_json AS frozen_policy FROM upgrade_item i
        JOIN upgrade_run r ON r.id=i.run_id
        JOIN upgrade_rule u ON u.id=r.rule_id AND u.version=r.rule_version AND u.root_id=r.root_id
        JOIN asset_root b ON b.id=r.root_id
        WHERE i.id=? AND i.state=? AND r.state=? AND u.enabled=1 AND u.deleted_at IS NULL
        AND (b.health='healthy' OR (? IS NOT NULL AND b.health='incomplete'
          AND b.reason='local_change_pending' AND EXISTS(
            SELECT 1 FROM local_mutation_intent l WHERE l.id=? AND l.root_id=b.id
            AND l.owner_id=i.id AND l.state='prepared' AND l.prepared_change_seq=b.change_seq)))""",
        (item_id, "executing" if executing else "review", "authorized" if executing else "preview", intent_id, intent_id),
    ).fetchone())
    data = snapshot(conn, item_id)
    observation = json.loads(data["observation_json"])
    old, new = data["old"], data["new"]
    policy = upgrades.Policy.model_validate_json(row["policy_json"])
    require(
        observation.get("status") == "verified"
        and policy.autoReplace and policy.matches(observation["identity"])
        and policy == upgrades.Policy.model_validate_json(row["frozen_policy"])
        and old["ownership"] == new["ownership"] == "system"
        and new["state"] == "candidate"
    )
    old_refs = conn.execute(
        "SELECT kind,owner FROM cloud_file_reference WHERE active=1 AND file_id=?",
        (old["id"],),
    ).fetchall()
    require([tuple(ref) for ref in old_refs] == [("asset", data["version_id"])])
    references = conn.execute(
        "SELECT kind,owner FROM cloud_file_reference WHERE active=1 AND file_id=?",
        (new["id"],),
    ).fetchall()
    require([tuple(ref) for ref in references] == ([("upgrade", item_id)] if executing else []))
    for query, params in (
        ("""SELECT 1 FROM pipeline_task WHERE state IN ('pending_transfer','transferring')
              AND (cloud_drive_id=? OR cloud_drive_id IS NULL)
              AND (next_run_at IS NULL OR next_run_at<=?) LIMIT 1""",
         (new["drive_id"], datetime.now(timezone.utc).isoformat())),
        ("""SELECT 1 FROM pipeline_task WHERE cloud_drive_id=? AND cloud_file_id=?
            AND state NOT IN ('completed','cancelled')""", (new["drive_id"], new["fid"])),
        ("""SELECT 1 FROM upgrade_acquisition a
            LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
            JOIN upgrade_item i ON i.id=COALESCE(m.item_id,a.item_id)
            WHERE i.asset_id=? AND i.version_id=? AND a.state IN ('authorized','observe_only')""",
         (data["asset_id"], data["version_id"])),
    ):
        require(not conn.execute(query, params).fetchone())
    before, after = (existing_inspection(conn, file["id"]) for file in (old, new))
    if before is None or after is None:
        raise ValueError("新旧文件规格尚未核验")
    require(
        before.codec and after.codec and before.audio and after.audio
        and (before.codec == after.codec or policy.codec == after.codec)
        and set(before.audio) <= set(after.audio)
        and verified_compare(policy, before, after) == "upgrade"
        and verified_compare(policy, after, after) == "satisfied"
    )
    # Track comparison omits catalog constraints (filename terms and size maximum).
    candidate = require(conn.execute(
        "SELECT original_path, size FROM cloud_file WHERE id=?", (new["id"],)
    ).fetchone())
    require(upgrades.compare(policy, before.as_values(), after.as_values(),
                             candidate["original_path"], candidate["size"]) != "excluded")
    return {
        "ruleId": row["rule_id"], "ruleVersion": row["version"],
        "oldFingerprint": current_fingerprint(conn, old["id"]),
        "newFingerprint": current_fingerprint(conn, new["id"]),
        "oldSpecs": before.as_values(), "newSpecs": after.as_values(),
    }

"""Only structured track observations can promote filename hints to an automatic switch."""

from __future__ import annotations

import json
import os
from pathlib import PurePosixPath
import sqlite3

from app.application import upgrades, replacement, upgrade_acquisition
from app.application.acquisition import stamp
from app.application.replacement import require
from app.repositories import write_transaction


def enabled():
    return (
        replacement.enabled()
        and os.getenv("AUTOMEDIA_ENABLE_AUTO_UPGRADE") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
    )


async def measure(client, file):
    parent = str(PurePosixPath(file["path"]).parent)
    rows = await client.list(parent, strict=True, fresh=True, max_items=20001)
    require(len(rows) < 20001)
    matches = [r for r in rows if r.id == file["fid"]]
    require(len(matches) == 1)
    f = matches[0]
    require(
        not f.is_directory
        and (f.size, f.pickcode, f.path) == (file["size"], file["pickcode"], file["path"])
    )
    tracks = require(getattr(f, "media_specs", None))
    require(
        isinstance(tracks, dict)
        and tracks.get("resolution") in (720, 1080, 2160)
        and tracks.get("depth") in (8, 10, 12)
        and tracks.get("dynamic") in ("SDR", "HDR", "DV")
    )
    values = {k: tracks.get(k) for k in ("resolution", "depth", "dynamic", "codec", "audio")}
    require(
        all(
            v is None or (isinstance(v, str) and len(v) <= 64)
            for v in (values["audio"], values["codec"])
        )
    )
    return values


async def step(engine):
    if not enabled():
        return False
    conn = engine.conn
    item = conn.execute("""SELECT i.*,r.version,r.policy_json FROM upgrade_item i
        JOIN upgrade_run r ON r.id=i.run_id AND r.state='preview'
        JOIN upgrade_rule u ON r.rule_id=u.id AND r.rule_version=u.version AND u.enabled=1
        WHERE i.state='review' AND i.reason='probe_required' AND i.file_id IS NOT NULL
        ORDER BY r.created_at LIMIT 1""").fetchone()
    if not item:
        return False
    reason = "evidence_missing"
    try:
        run = upgrade_acquisition.valid(conn, item["run_id"], engine.config)
        data = replacement.snapshot(conn, item["id"])
        policy = upgrades.Policy.model_validate_json(run["policy_json"])
        old, new = data["old"], data["new"]
        require(old["ownership"] == new["ownership"] == "system" and new["state"] == "candidate")
        _, client = engine.drive(old["drive_id"])
        before = await measure(client, old)
        after = await measure(client, new)
        with write_transaction(conn):
            require(enabled() and data == replacement.snapshot(conn, item["id"]))
            upgrade_acquisition.valid(conn, item["run_id"], engine.config)
            for f, values in ((old, before), (new, after)):
                conn.execute(
                    """INSERT INTO media_spec_evidence(file_id,size,pickcode,source,spec_json,observed_at)
                    VALUES(?,?,?,'provider',?,?)""",
                    (
                        f["id"],
                        f["size"],
                        f["pickcode"],
                        json.dumps(values, sort_keys=True),
                        stamp(),
                    ),
                )
            name = conn.execute(
                "SELECT original_path FROM cloud_file WHERE id=?", (new["id"],)
            ).fetchone()[0]
            reason = upgrades.compare(policy, before, after, PurePosixPath(name).name, new["size"])
            hints = upgrades.specs(name)
            if any(v is not None and after[k] != v for k, v in hints.items()):
                reason = "spec_conflict"
            if reason == "upgrade":
                replacement.authorize(
                    conn,
                    item["run_id"],
                    item["version"],
                    [dict(id=item["id"], fileId=item["file_id"], versionId=item["version_id"])],
                    run["root_id"],
                    automatic=True,
                )
                return True
    except (ValueError, RuntimeError, KeyError, OSError, sqlite3.IntegrityError):
        reason = "evidence_missing"
    with write_transaction(conn):
        conn.execute(
            "UPDATE upgrade_item SET reason=? WHERE id=? AND state='review'", (reason, item["id"])
        )
    return True

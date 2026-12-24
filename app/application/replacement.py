"""Serialized version switches. An ambiguous provider write is only observed on resume."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.application.acquisition import stamp
from app.application.transfer_recovery import verify_source
from app.file_work import filesystem_work
from app.repositories import write_transaction
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.local_media import LocalMediaWrites
from app.services.strm import build_strm_url, parse_signed_redirect_url


def enabled():
    return (
        os.getenv("AUTOMEDIA_ENABLE_VERIFIED_115_WRITES") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_REPLACEMENTS") != "1"
    )


def require(value):
    if not value:
        raise ValueError("版本、文件或授权已变化，请重新核对")
    return value


def snapshot(conn, key):
    row = require(
        conn.execute(
            """SELECT i.id,i.run_id,i.file_id,i.version_id,i.asset_id,r.root_id,a.path,
        v.observation_json,b.binding_version,ref.file_id AS old_id FROM upgrade_item i
        JOIN upgrade_run r ON r.id=i.run_id JOIN media_asset a ON a.root_id=r.root_id AND a.id=i.asset_id
        JOIN asset_version v ON v.id=a.current_version_id AND v.id=i.version_id
        JOIN asset_root b ON b.id=r.root_id JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.active=1 AND ref.kind='asset'
        WHERE a.state='present' AND i.id=?""",
            (key,),
        ).fetchone()
    )
    data = dict(row)
    for role, identifier in (("old", row["old_id"]), ("new", row["file_id"])):
        f = require(conn.execute("SELECT * FROM cloud_file WHERE id=?", (identifier,)).fetchone())
        require(
            f["identity_json"]
            and json.loads(f["identity_json"]) == json.loads(row["observation_json"])["identity"]
        )
        data[role] = {
            k: f[k]
            for k in ("id", "path", "fid", "pickcode", "drive_id", "size", "ownership", "state")
        }
    require(data["old"]["drive_id"] == data["new"]["drive_id"] and row["old_id"] != row["file_id"])
    require(data["old"]["state"] == "delivered")
    return data


def authorize_automatic(conn, item_id):
    from app.application.automatic_replacement import check

    with write_transaction(conn):
        permit = check(conn, item_id)
        data = snapshot(conn, item_id)
        require(not conn.execute(
            """SELECT 1 FROM organize_plan p JOIN upgrade_item i ON i.id=p.id
               JOIN upgrade_run r ON r.id=i.run_id
               WHERE p.intent='automatic_upgrade' AND p.state='cancelled'
               AND i.asset_id=? AND i.version_id=? AND i.file_id=? AND r.rule_id=? AND r.rule_version=?""",
            (data["asset_id"],data["version_id"],data["file_id"],permit["ruleId"],permit["ruleVersion"]),
        ).fetchone())
        run = conn.execute("SELECT version FROM upgrade_run WHERE id=?", (data["run_id"],)).fetchone()
        # Do not replace another item's review with a skipped outcome.
        require(not conn.execute(
            "SELECT 1 FROM upgrade_item WHERE run_id=? AND id!=? AND state!='satisfied'",
            (data["run_id"], item_id),
        ).fetchone())
        return authorize(
            conn, data["run_id"], run["version"],
            [dict(id=item_id, fileId=data["file_id"], versionId=data["version_id"])],
            data["root_id"], automatic=permit,
        )


def authorize(conn, run, version, items, root, *, restore=None, automatic=None, manual_wash=None):
    require(enabled() and items)
    require(not manual_wash or (automatic is None and len(items)==1 and bool(restore)==bool(manual_wash.get("undo"))))
    require(not conn.execute(
        """SELECT 1 FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
           JOIN upgrade_item active ON active.id=COALESCE(m.item_id,a.item_id)
           JOIN upgrade_item wanted ON wanted.run_id=? AND wanted.asset_id=active.asset_id
           WHERE a.state IN ('authorized','observe_only') AND wanted.version_id=active.version_id LIMIT 1""", (run,),
    ).fetchone())
    require(
        conn.execute(
            """UPDATE upgrade_run SET state='authorized',version=version+1
        WHERE id=? AND root_id=? AND version=? AND state='preview' AND rule_id IS ?""",
            (run, root, version, automatic['ruleId'] if automatic else None),
        ).rowcount
    )
    for selected in items:
        key = selected["id"]
        if restore is None and automatic is None:
            from app.application.upgrades import select_frozen_option
            select_frozen_option(conn, run, key, selected["fileId"], selected["versionId"])
        data = snapshot(conn, key)
        from app.application.wash_reservations import require_asset_unreserved
        owner=manual_wash or {}
        require_asset_unreserved(conn,data["asset_id"],data["version_id"],
            candidate_id=data["file_id"],owner_member_id=owner.get("member_id"),
            owner_batch_id=owner.get("batch_id"),owner_lease=owner.get("lease_token"))
        if manual_wash:
            require(data["old"]["ownership"]=="system")
        require(
            data["run_id"] == run
            and data["file_id"] == selected["fileId"]
            and data["version_id"] == selected["versionId"]
        )
        require(data["old"]["ownership"] == "system" or (
            data["old"]["ownership"] == "user" and selected.get("confirmOwned") is True
        ))
        require(
            data["new"]["ownership"] == "system"
            and data["new"]["state"] == ("protected" if restore else "candidate")
        )
        require(
            not conn.execute(
                "SELECT 1 FROM cloud_file_reference WHERE active=1 AND file_id=?",
                (data["file_id"],),
            ).fetchone()
        )
        require(
            not conn.execute(
                """SELECT 1 FROM pipeline_task WHERE cloud_drive_id=? AND cloud_file_id=?
           AND state NOT IN ('completed','cancelled')""",
                (data["new"]["drive_id"], data["new"]["fid"]),
            ).fetchone()
        )
        require(
            conn.execute(
                "UPDATE upgrade_item SET state='authorized' WHERE id=? AND state='review'", (key,)
            ).rowcount
        )
        old, new = map(lambda f: PurePosixPath(data[f]["path"]), ("old", "new"))
        # Distinct name preserves the old signed path throughout the switch.
        dest = str(new if restore else old.with_name(f"{old.stem}.v-{key}{new.suffix}"))
        data.update(dest=dest, restore=restore)
        if automatic:
            data['automatic'] = automatic
        if manual_wash:
            data["manual_wash"]={k:v for k,v in manual_wash.items() if k!="lease_token"}
        conn.execute(
            "INSERT INTO organize_plan VALUES(?,?,?,1,'authorized',?,?,?)",
            (
                key,
                "manual_wash" if manual_wash else ("automatic_upgrade" if automatic else ("recovery" if restore else "manual_upgrade")),
                run,
                data["asset_id"],
                json.dumps(data),
                stamp(),
            ),
        )
        conn.execute(
            "INSERT INTO cloud_file_reference VALUES(?,'upgrade',?,1)", (data["file_id"], key)
        )
    conn.execute(
        "UPDATE upgrade_item SET state='skipped' WHERE run_id=? AND state NOT IN ('authorized','satisfied')",
        (run,),
    )
    return {"id": run, "version": version + 1}


def proof(f, path):
    return dict(
        id=f["fid"],
        path=path,
        name=PurePosixPath(path).name,
        size=f["size"],
        pickcode=f["pickcode"],
    )


def validate(conn, data):
    require(all(data[k] == v for k, v in snapshot(conn, data["id"]).items()))
    require(
        conn.execute(
            """SELECT 1 FROM organize_plan WHERE id=? AND state='executing'""", (data["id"],)
        ).fetchone()
    )


def require_write_authority(conn, data, intent_id=None):
    validate(conn, data)
    require(enabled())
    if data.get("automatic"):
        from app.application.automatic_replacement import check

        require(check(conn, data["id"], executing=True, intent_id=intent_id) == data["automatic"])
    if data.get("manual_wash"):
        from app.application.manual_wash_dispatch import require_authority
        require_authority(conn,data,intent_id=intent_id)


async def mutate(conn, client, data, action, source, target, *, observe_only=False):
    key = data["id"] + "/" + action
    new = data["new"]
    previous = conn.execute("SELECT * FROM cloud_operation WHERE id=?", (key,)).fetchone()
    if previous and previous["state"] == "verified":
        return
    if not previous:
        require(not observe_only)
        await verify_source(client, proof(new, source))
        parent = str(PurePosixPath(target).parent)
        cid = await client._get_dir_id(parent, fresh=True)
        listing = await client.list_bound_directory(parent, cid, max_items=20001)
        require(
            len(listing) < 20001 and all(f.path.casefold() != target.casefold() for f in listing)
        )
        with write_transaction(conn):
            require_write_authority(conn, data)
            conn.execute(
                "INSERT INTO cloud_operation VALUES(?,?,?,'submitting',?,?)",
                (
                    key,
                    data["id"],
                    action,
                    json.dumps(dict(source=source, target=target, cid=cid)),
                    stamp(),
                ),
            )
        if action == "rename":
            await client.rename_file(new["fid"], PurePosixPath(target).name)
        else:
            await client.move_file_id(new["fid"], cid)
    else:
        request = json.loads(previous["request_json"])
        require(request["source"] == source and request["target"] == target)
        require(
            request["cid"]
            == await client._get_dir_id(str(PurePosixPath(target).parent), fresh=True)
        )
    await verify_source(client, proof(new, target))
    with write_transaction(conn):
        conn.execute("UPDATE cloud_operation SET state='verified' WHERE id=?", (key,))


def publish(conn, config, data, *, preflight=False):
    validate(conn, data)
    owner = LocalMediaWrites(conn, config, owner_id=data["id"])
    root = require(owner.root)
    require(root["id"] == data["root_id"] and root["binding_version"] == data["binding_version"])
    path = data["path"]
    require(path.lower().endswith(".strm"))
    old, new = data["old"], data["new"]
    payload = build_strm_url(config.redirectBaseURL, data["dest"], new["pickcode"], new["drive_id"])

    def read():
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
            return reader.read(path, 65536)

    current = read()
    if data.get("manual_wash"):
        from app.application.manual_wash_dispatch import validate_local
        validate_local(conn,data,current,payload)
    if current.data != payload.encode():
        require(sha256(current.data).hexdigest() == json.loads(data["observation_json"])["sha256"])
        require(
            parse_signed_redirect_url(current.data.decode())
            == (old["path"], old["pickcode"], old["drive_id"])
        )
        if preflight:
            return
        require_write_authority(conn, data)
        if data.get("automatic") or data.get("manual_wash"):
            owner.write_text(
                Path(root["path"]) / path, payload, expected=current,
                authorize=lambda intent: require_write_authority(conn, data, intent),
            )
        else:
            owner.write_text(Path(root["path"]) / path, payload, expected=current)
    if preflight:
        return
    with write_transaction(conn):
        validate(conn, data)
        actual = read()
        if data.get("manual_wash"):
            from app.application.manual_wash_dispatch import validate_local, require_receipt_authority
            validate_local(conn,data,actual,payload)
            require_receipt_authority(conn,data)
        require(
            actual.data == payload.encode()
            and parse_signed_redirect_url(actual.data.decode())
            == (data["dest"], new["pickcode"], new["drive_id"])
        )
        commit(conn, data, actual, datetime.now(timezone.utc))


def commit(conn, data, actual, now):
    key, asset = data["id"], data["asset_id"]
    old, new = data["old"], data["new"]
    at = now.isoformat()
    scan = "upgrade:" + key
    seq = conn.execute(
        "SELECT change_seq FROM asset_root WHERE id=?", (data["root_id"],)
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO asset_scan(id,root_id,binding_version,base_change_seq,status,started_at,
        lease_until,finished_at,reason,strm_count) VALUES(?,?,?,?,'delivery',?,?,?,'upgrade',1)""",
        (scan, data["root_id"], data["binding_version"], seq, at, at, at),
    )
    obs = json.loads(data["observation_json"])
    obs.update(sha256=sha256(actual.data).hexdigest(), size=actual.size, mtime_ns=actual.mtime_ns)
    fingerprint = sha256(
        json.dumps(
            {k: v for k, v in obs.items() if k not in {"mtime_ns", "size"}}, sort_keys=True
        ).encode()
    ).hexdigest()
    conn.execute(
        """INSERT INTO asset_version(id,asset_id,fingerprint,observation_json,scan_id,created_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(asset_id,fingerprint) DO NOTHING""",
        (str(uuid4()), asset, fingerprint, json.dumps(obs, sort_keys=True), scan, at),
    )
    version = conn.execute(
        "SELECT id FROM asset_version WHERE asset_id=? AND fingerprint=?", (asset, fingerprint)
    ).fetchone()[0]
    require(
        conn.execute(
            "UPDATE media_asset SET current_version_id=?,last_seen_scan_id=? WHERE id=? AND current_version_id=?",
            (version, scan, asset, data["version_id"]),
        ).rowcount
    )
    if obs["identity"]["kind"] == "tv":
        conn.execute(
            """INSERT OR IGNORE INTO episode_asset_identity SELECT ?,episode_id,output_tmdb_id,output_season,output_episode,?
            FROM episode_asset_identity WHERE asset_version_id=?""",
            (version, at, data["version_id"]),
        )
        require(
            conn.execute(
                "SELECT 1 FROM episode_asset_identity WHERE asset_version_id=?", (version,)
            ).fetchone()
        )
    conn.execute(
        "UPDATE cloud_file_reference SET active=0 WHERE (kind='asset' AND owner=?) OR (kind='upgrade' AND owner=?)",
        (data["version_id"], key),
    )
    conn.execute(
        "INSERT INTO cloud_file_reference VALUES(?,'asset',?,1) ON CONFLICT DO UPDATE SET active=1",
        (new["id"], version),
    )
    conn.execute(
        "UPDATE cloud_file SET state='delivered',path=?,observed_at=? WHERE id=?",
        (data["dest"], at, new["id"]),
    )
    conn.execute(
        "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
        (new["id"], data["dest"], json.dumps({"upgrade": key}), at),
    )
    conn.execute("UPDATE cloud_file SET state='protected' WHERE id=?", (old["id"],))
    evidence={k:v for k,v in data.items() if k!="washLease"}
    conn.execute(
        "INSERT INTO upgrade_receipt VALUES(?,?,?,?,?,?)",
        (key, key, data["version_id"], version, json.dumps(evidence), at),
    )
    conn.execute(
        "INSERT INTO recycle_entry VALUES(?,?,?,?,1,?)",
        (
            str(uuid4()),
            key,
            old["id"],
            "protected" if old["ownership"] == "system" else "review",
            (now + timedelta(days=7)).isoformat(),
        ),
    )
    conn.execute("UPDATE upgrade_item SET state='completed' WHERE id=?", (key,))
    conn.execute("UPDATE organize_plan SET state='completed',version=version+1 WHERE id=?", (key,))
    conn.execute(
        """UPDATE upgrade_run SET state='completed',version=version+1 WHERE id=?
        AND NOT EXISTS(SELECT 1 FROM upgrade_item WHERE run_id=? AND state IN ('authorized','executing','uncertain'))""",
        (data["run_id"], data["run_id"]),
    )
    if data.get("manual_wash"):
        from app.application.manual_wash_dispatch import finish_member
        finish_member(conn,data,version,at)
    if data["restore"]:
        conn.execute(
            "UPDATE recycle_entry SET state='restored',version=version+1 WHERE id=?",
            (data["restore"],),
        )
        if not data.get("manual_wash"):
            identity = obs["identity"]
            conn.execute(
                """UPDATE upgrade_rule SET enabled=0,version=version+1 WHERE root_id=? AND deleted_at IS NULL
                AND json_extract(policy_json,'$.tmdbId')=? AND json_extract(policy_json,'$.kind')=?""",
                (data["root_id"], identity["tmdb_id"], identity["kind"]),
            )


def claim_automatic_observation(conn, now):
    """Claim one delayed read-back of a complete issued move sequence, never a new write."""
    if os.getenv("AUTOMEDIA_ENABLE_AUTO_REPLACE") != "1":
        return None
    since = (now - timedelta(minutes=2)).isoformat()
    rows = conn.execute(
        """SELECT p.*, c.id AS operation_id FROM organize_plan p
           JOIN cloud_operation c ON c.plan_id=p.id
           WHERE p.intent='automatic_upgrade' AND p.state='uncertain'
           AND c.state='submitting' AND c.created_at<=?
           AND json_extract(c.request_json,'$.automaticObservation') IS NULL
           ORDER BY c.created_at,c.id LIMIT 8""", (since,),
    ).fetchall()
    for row in rows:
        data = json.loads(row["plan_json"])
        # Never initiate the next operation from an uncertain plan: the
        # complete required sequence must already be present in the journal.
        source = PurePosixPath(data["new"]["path"])
        stage = str(source.with_name(PurePosixPath(data["dest"]).name))
        required = {"rename", "move"} if stage != data["dest"] else {"rename"}
        issued = {record[0] for record in conn.execute(
            "SELECT action FROM cloud_operation WHERE plan_id=? AND state IN ('submitting','verified')",
            (row["id"],),
        )}
        if issued == required:
            conn.execute(
                """UPDATE cloud_operation SET request_json=json_set(request_json,'$.automaticObservation',?)
                   WHERE plan_id=?""", (now.isoformat(), row["id"]),
            )
            return row
    return None


async def step(engine):
    if not enabled():
        return False
    conn = engine.conn
    with write_transaction(conn):
        row = conn.execute("""SELECT * FROM organize_plan WHERE state IN ('authorized','executing')
            AND intent IN ('manual_upgrade','recovery','automatic_upgrade') ORDER BY state='executing' DESC,created_at LIMIT 1""").fetchone()
        observe_only = row is None
        if observe_only:
            row = claim_automatic_observation(conn, datetime.now(timezone.utc))
        if not row:
            return False
        data = json.loads(row["plan_json"])
        if observe_only and not data.get("observeOnly"):
            data["observeOnly"] = True
            conn.execute("UPDATE organize_plan SET plan_json=? WHERE id=?", (json.dumps(data), data["id"]))
        observe_only = bool(data.get("observeOnly"))
        conn.execute("UPDATE organize_plan SET state='executing' WHERE id=?", (data["id"],))
        conn.execute("UPDATE upgrade_item SET state='executing' WHERE id=?", (data["id"],))
    try:
        old, new = data["old"], data["new"]
        _, client = engine.drive(old["drive_id"])
        await filesystem_work(
            conn, lambda: None, lambda own, stop: publish(own, engine.config, data, preflight=True)
        )
        await verify_source(client, proof(old, old["path"]))
        if not data["restore"]:
            stage = str(PurePosixPath(new["path"]).with_name(PurePosixPath(data["dest"]).name))
            await mutate(conn, client, data, "rename", new["path"], stage, observe_only=observe_only)
            if stage != data["dest"]:
                await mutate(conn, client, data, "move", stage, data["dest"], observe_only=observe_only)
        await verify_source(client, proof(new, data["dest"]))
        await verify_source(client, proof(old, old["path"]))
        await filesystem_work(
            conn, lambda: None, lambda own, stop: publish(own, engine.config, data)
        )
    except Exception:
        with write_transaction(conn):
            conn.execute(
                "UPDATE organize_plan SET state='uncertain',version=version+1 WHERE id=? AND state='executing'",
                (data["id"],),
            )
            conn.execute(
                "UPDATE upgrade_item SET state='uncertain',reason='verify_operation' WHERE id=? AND state='executing'",
                (data["id"],),
            )
    return True


def cancel_unused(conn, key: str, version: int, root: str) -> dict:
    """Release a not-yet-started replacement without touching either file."""
    with write_transaction(conn):
        row = require(conn.execute(
            """SELECT p.id,i.run_id FROM organize_plan p
               JOIN upgrade_item i ON i.id=p.id JOIN upgrade_run r ON r.id=i.run_id
               WHERE p.id=? AND p.version=? AND r.root_id=?
                 AND p.intent IN ('manual_upgrade','automatic_upgrade')
                 AND p.state='authorized' AND i.state='authorized' AND r.state='authorized'
                 AND NOT EXISTS(SELECT 1 FROM cloud_operation c WHERE c.plan_id=p.id)
                 AND NOT EXISTS(SELECT 1 FROM local_mutation_intent l WHERE l.owner_id=p.id)
                 AND NOT EXISTS(SELECT 1 FROM upgrade_receipt u WHERE u.item_id=i.id)""",
            (key,version,root),
        ).fetchone())
        conn.execute(
            "UPDATE organize_plan SET state='cancelled',version=version+1 WHERE id=?", (key,),
        )
        conn.execute("UPDATE upgrade_item SET state='cancelled',reason='cancelled' WHERE id=?", (key,))
        conn.execute(
            "UPDATE cloud_file_reference SET active=0 WHERE kind='upgrade' AND owner=? AND active=1", (key,),
        )
        conn.execute(
            """UPDATE upgrade_run SET state=CASE WHEN EXISTS(
                SELECT 1 FROM upgrade_item i WHERE i.run_id=upgrade_run.id AND i.state='completed')
                THEN 'completed' ELSE 'cancelled' END,version=version+1
              WHERE id=? AND NOT EXISTS (SELECT 1 FROM upgrade_item i WHERE i.run_id=upgrade_run.id
                AND i.state IN ('authorized','executing','uncertain'))""", (row["run_id"],),
        )
    return dict(id=key,version=version+1,state="cancelled")


def restore(conn, key, version, root):
    entry = require(
        conn.execute(
            """SELECT e.*,u.new_version,i.asset_id,r.policy_json FROM recycle_entry e
          JOIN upgrade_receipt u ON u.id=e.receipt_id JOIN upgrade_item i ON i.id=u.item_id
          JOIN upgrade_run r ON r.id=i.run_id WHERE e.id=? AND e.version=? AND e.state IN ('kept','protected')
          AND r.root_id=?""",
            (key, version, root),
        ).fetchone()
    )
    # Batch receipts require the dedicated latest-eligible undo workflow;
    # the legacy one-off restore may otherwise pause unrelated old rules.
    require(not conn.execute("SELECT 1 FROM wash_member WHERE receipt_id=?",(entry["receipt_id"],)).fetchone())
    run, item = str(uuid4()), str(uuid4())
    conn.execute(
        "INSERT INTO upgrade_run VALUES(?,?,NULL,NULL,?,'preview',1,?)",
        (run, root, entry["policy_json"], stamp()),
    )
    conn.execute(
        "INSERT INTO upgrade_item VALUES(?,?,?,?,?,NULL,'review','restore')",
        (item, run, entry["asset_id"], entry["new_version"], entry["file_id"]),
    )
    result = authorize(
        conn,
        run,
        1,
        [dict(id=item, versionId=entry["new_version"], fileId=entry["file_id"])],
        root,
        restore=key,
    )
    conn.execute("UPDATE recycle_entry SET state='restoring',version=version+1 WHERE id=?", (key,))
    return result

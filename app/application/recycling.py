"""Due recycling with a once-only, irrevocable provider submission guard."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path, PurePosixPath
from hashlib import sha256

from app.application.replacement import proof, require
from app.application.transfer_recovery import verify_source
from app.file_work import filesystem_work
from app.repositories import write_transaction
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.local_media import LocalMediaWrites
from app.services.strm import parse_signed_redirect_url


def enabled():
    return (
        os.getenv("AUTOMEDIA_ENABLE_VERIFIED_115_WRITES") == "1"
        and os.getenv("AUTOMEDIA_ENABLE_RECYCLE") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_RECYCLE") != "1"
    )


def eligible(conn, entry, now):
    row = require(
        conn.execute(
            """SELECT e.*,u.new_version,u.committed_at,u.evidence_json,v.observation_json
        FROM recycle_entry e JOIN upgrade_receipt u ON u.id=e.receipt_id
        JOIN asset_version v ON v.id=u.new_version JOIN media_asset a ON a.id=v.asset_id
        AND a.current_version_id=v.id AND a.state='present'
        WHERE e.id=? AND e.version=? AND e.state IN ('protected','authorized') AND e.due_at<=?""",
            (entry["id"], entry["version"], now.isoformat()),
        ).fetchone()
    )
    data = json.loads(row["evidence_json"])
    old = data["old"]
    require(old["id"] == row["file_id"])
    require(
        (
            old["ownership"] == "system"
            and datetime.fromisoformat(row["committed_at"]) + timedelta(days=7) <= now
        )
        or (old["ownership"] == "user" and row["state"] == "authorized")
    )
    require(
        conn.execute(
            """SELECT 1 FROM cloud_file WHERE id=? AND state='protected' AND drive_id=? AND fid=?
        AND size=? AND pickcode=? AND path=? AND ownership=?""",
            (
                old["id"],
                old["drive_id"],
                old["fid"],
                old["size"],
                old["pickcode"],
                old["path"],
                old["ownership"],
            ),
        ).fetchone()
    )
    require(
        not conn.execute(
            "SELECT 1 FROM cloud_file_reference WHERE file_id=? AND active=1", (old["id"],)
        ).fetchone()
    )
    require(
        not conn.execute(
            """SELECT 1 FROM pipeline_task WHERE cloud_drive_id=? AND cloud_file_id=?
        AND state NOT IN ('completed','cancelled')""",
            (old["drive_id"], old["fid"]),
        ).fetchone()
    )
    require(
        not conn.execute(
            """SELECT 1 FROM organize_plan WHERE target=? AND state IN ('authorized','executing','uncertain')""",
            (data["asset_id"],),
        ).fetchone()
    )
    require(
        conn.execute(
            """SELECT 1 FROM cloud_file_reference WHERE file_id=? AND kind='asset' AND owner=? AND active=1""",
            (data["new"]["id"], row["new_version"]),
        ).fetchone()
    )
    require(
        not conn.execute(
            """SELECT 1 FROM media_asset a JOIN asset_delivery_receipt r ON a.current_version_id=r.asset_version_id
        WHERE r.drive_id=? AND r.cloud_file_id=?""",
            (old["drive_id"], old["fid"]),
        ).fetchone()
    )
    return data, json.loads(row["observation_json"])


def verify_local(conn, config, data, obs):
    root = require(LocalMediaWrites(conn, config).root)
    require(root["id"] == data["root_id"] and root["binding_version"] == data["binding_version"])
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, root)
        payload = reader.read(data["path"], 65536).data
    require(sha256(payload).hexdigest() == obs["sha256"])
    require(
        parse_signed_redirect_url(payload.decode())
        == (data["dest"], data["new"]["pickcode"], data["new"]["drive_id"])
    )


async def step(engine, now=None):
    if not enabled():
        return False
    now = now or datetime.now(timezone.utc)
    conn = engine.conn
    entry = conn.execute(
        """SELECT * FROM recycle_entry WHERE state IN ('protected','authorized') AND due_at<=?
        ORDER BY due_at LIMIT 1""",
        (now.isoformat(),),
    ).fetchone()
    if not entry:
        return False
    key = "recycle/" + entry["id"]
    try:
        data, obs = eligible(conn, entry, now)
        old = data["old"]
        _, client = engine.drive(old["drive_id"])
        await verify_source(client, proof(data["new"], data["dest"]))
        parent = str(PurePosixPath(old["path"]).parent)
        cid = await client._get_dir_id(parent, fresh=True)
        listing = await client.list_bound_directory(parent, cid, max_items=20001)
        require(
            len(listing) < 20001
            and any(
                f.id == old["fid"]
                and f.parent_id == cid
                and f.size == old["size"]
                and not f.is_directory
                and f.path == old["path"]
                and f.pickcode == old["pickcode"]
                for f in listing
            )
        )
        await filesystem_work(
            conn, lambda: None, lambda own, stop: verify_local(own, engine.config, data, obs)
        )
        with write_transaction(conn):
            require(enabled() and eligible(conn, entry, now) == (data, obs))
            conn.execute(
                "INSERT INTO cloud_operation VALUES(?,?,'recycle','submitting',?,?)",
                (
                    key,
                    entry["receipt_id"],
                    json.dumps(dict(fid=old["fid"], cid=cid)),
                    now.isoformat(),
                ),
            )
            conn.execute(
                "UPDATE recycle_entry SET state='uncertain',version=version+1 WHERE id=?",
                (entry["id"],),
            )
        await client.delete_file_id(old["fid"], parent_cid=cid)
        listing = await client.list_bound_directory(parent, cid, max_items=20001)
        require(len(listing) < 20001 and all(f.id != old["fid"] for f in listing))
        with write_transaction(conn):
            conn.execute("UPDATE cloud_operation SET state='verified' WHERE id=?", (key,))
            conn.execute(
                "UPDATE recycle_entry SET state='recycled',version=version+1 WHERE id=?",
                (entry["id"],),
            )
            conn.execute("UPDATE cloud_file SET state='recycled' WHERE id=?", (old["id"],))
    except Exception:
        with write_transaction(conn):
            conn.execute(
                "UPDATE recycle_entry SET state='review',version=version+1 WHERE id=? AND version=?",
                (entry["id"], entry["version"]),
            )
    return True

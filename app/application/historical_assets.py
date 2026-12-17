"""Bind one existing STRM to a verified 115 file without moving or deleting it."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.application.acquisition import stamp
from app.config import AppPaths
from app.contracts.strm import verify_redirect_signature
from app.file_work import file_io
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import RootReader, load_signing_key
from app.services.strm import parse_redirect_url


def require(condition):
    if not condition:
        raise ValueError("历史文件或凭据已变化")


def snapshot(conn, config, key, cmd):
    root = config.inventory.get("rootId")
    require(root and config.inventory.get("bindingVersion") == cmd.version)
    catalog = CatalogQuery(conn)
    require(catalog.root(root, include_local_changes=False)["inventory_state"] == "current")
    binding = catalog.store.root(root)
    require(binding["binding_version"] == cmd.version and binding["path"] == config.localMediaRoot)
    asset = conn.execute(
        """SELECT a.path,v.observation_json FROM media_asset a
           JOIN asset_version v ON v.asset_id=a.id AND v.id=a.current_version_id
           WHERE a.id=? AND a.root_id=? AND a.state='present' AND v.id=?
           AND NOT EXISTS (SELECT 1 FROM cloud_file_reference
                           WHERE kind='asset' AND owner=v.id AND active=1)
           AND NOT EXISTS (SELECT 1 FROM organize_plan
                           WHERE target=a.id AND state IN ('authorized','executing','uncertain'))
           AND NOT EXISTS (SELECT 1 FROM artifact_write_intent
                           WHERE root_id=a.root_id AND path=a.path AND state='prepared')""",
        (key, root, cmd.versionId),
    ).fetchone()
    require(asset)
    obs = json.loads(asset["observation_json"])
    require(
        obs.get("status") == "verified" and obs.get("identity") and obs["identity"].get("tmdb_id")
    )
    require(asset["path"].lower().endswith(".strm") and obs.get("path") == asset["path"])
    return dict(binding=binding, path=asset["path"], digest=obs["sha256"], identity=obs["identity"])


def signed_source(snapshot):
    root = snapshot["binding"]
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, root)
        content = reader.read(snapshot["path"], 65536).data
    require(sha256(content).hexdigest() == snapshot["digest"])
    text = content.decode("utf-8-sig").strip()
    require(len(text.splitlines()) == 1)
    query = parse_qs(urlsplit(text).query, keep_blank_values=True)
    require(all(len(query.get(k, [])) == 1 for k in ("path", "pickcode", "driveId", "sig")))
    source = parse_redirect_url(text)
    if not source:
        raise ValueError("无法验证签名")
    path, pickcode, drive_id = source
    require(
        path.startswith("/")
        and str(PurePosixPath(path)) == path
        and ".." not in PurePosixPath(path).parts
    )
    require(all(value and not any(c in value for c in "\r\n\0") for value in source))
    signature = query["sig"][0]
    require(
        signature.isascii()
        and verify_redirect_signature(
            path, pickcode, drive_id, signature, load_signing_key(AppPaths.STRM_KEY)
        )
    )
    return path, pickcode, drive_id


def provenance(conn, key, cmd, before, source):
    """A receipt alone can describe an existing user file kept by the old organizer."""
    path, pickcode, drive_id = source
    receipts = conn.execute(
        """SELECT * FROM asset_delivery_receipt WHERE asset_version_id=?""", (cmd.versionId,)
    ).fetchall()
    if not receipts:
        require(cmd.ownership == "user")
        return None
    require(len(receipts) == 1)
    r = receipts[0]
    require(
        (
            r["asset_id"],
            r["root_id"],
            r["binding_version"],
            r["path"],
            r["expected_sha256"],
            r["cloud_path"],
            r["drive_id"],
        )
        == (
            key,
            before["binding"]["id"],
            cmd.version,
            before["path"],
            before["digest"],
            path,
            drive_id,
        )
    )
    require(r["completion_policy"] == "asset_delivery_v1" and r["cloud_file_id"])
    record = conn.execute(
        """SELECT j.discovered_files_json,t.transferred_cloud_file_id
           FROM pipeline_task t JOIN artifact_write_intent i ON t.delivery_intent_id=i.id
           JOIN transfer_job_task l ON l.task_id=t.id AND l.transfer_job_id=t.transfer_job_id
           JOIN transfer_job j ON j.id=l.transfer_job_id
           WHERE t.id=? AND t.state='completed' AND t.delivery_receipt_id=?
           AND i.id=? AND i.state='committed' AND i.committed_change_seq=?
           AND i.root_id=? AND i.binding_version=? AND i.path=? AND i.pickcode_sha256=?
           AND i.expected_sha256=? AND t.strm_expected_sha256=i.expected_sha256
           AND i.cloud_path=? AND t.cloud_path=i.cloud_path AND t.pickcode=?
           AND i.cloud_file_id=? AND t.cloud_file_id=i.cloud_file_id
           AND i.drive_id=? AND t.cloud_drive_id=i.drive_id AND j.drive_id=i.drive_id
           AND j.id=? AND j.state='completed' AND j.receive_phase='completed'
           AND j.submitted_at IS NOT NULL""",
        (
            r["task_id"],
            r["id"],
            r["intent_id"],
            r["change_seq"],
            r["root_id"],
            cmd.version,
            before["path"],
            sha256(pickcode.encode()).hexdigest(),
            before["digest"],
            path,
            pickcode,
            r["cloud_file_id"],
            drive_id,
            r["transfer_job_id"],
        ),
    ).fetchone()
    require(record)
    result = dict(receipt=r["id"], fid=r["cloud_file_id"])
    if cmd.ownership == "system":
        require(record["transferred_cloud_file_id"] == r["cloud_file_id"])
        files = json.loads(record["discovered_files_json"] or "[]")
        matches = [f for f in files if f["id"] == r["cloud_file_id"]]
        require(len(matches) == 1 and matches[0]["pickcode"] == pickcode)
        require(matches[0]["path"] and matches[0]["size"] > 0)
        result.update(
            original=matches[0]["path"], size=matches[0]["size"], transfer=r["transfer_job_id"]
        )
    return result


async def inspect(engine, key, cmd):
    conn = engine.conn
    before = snapshot(conn, engine.config, key, cmd)
    source = await file_io(signed_source, before)
    evidence = provenance(conn, key, cmd, before, source)
    path, pickcode, drive_id = source
    drive, client = engine.drive(drive_id)
    parent = str(PurePosixPath(path).parent)
    cid = await client._get_dir_id(parent, fresh=True)
    require(cid)
    files = await client.list_bound_directory(parent, cid, max_items=20001)
    require(len(files) <= 20000)
    matches = [f for f in files if f.path == path or f.pickcode == pickcode]
    require(len(matches) == 1)
    f = matches[0]
    require(
        not f.is_directory
        and f.parent_id == cid
        and f.path == path
        and f.pickcode == pickcode
        and f.name == PurePosixPath(path).name
        and f.id
        and f.size > 0
    )
    if evidence:
        require(f.id == evidence["fid"] and f.size == evidence.get("size", f.size))
    require(await file_io(signed_source, before) == source)
    require(engine.drive(drive_id)[0] == drive)
    return before, source, evidence, f.id, f.size, cid


def bind(engine, key, cmd, inspected):
    """Called in the same transaction as the command receipt, after all remote reads."""
    conn = engine.conn
    before, source, evidence, fid, size, cid = inspected
    require(snapshot(conn, engine.config, key, cmd) == before)
    require(provenance(conn, key, cmd, before, source) == evidence)
    path, pickcode, drive_id = source
    require(
        not conn.execute(
            "SELECT 1 FROM cloud_file WHERE drive_id=? AND (fid=? OR pickcode=? OR path=?)",
            (drive_id, fid, pickcode, path),
        ).fetchone()
    )
    facts = evidence or {}
    file_id, now = str(uuid4()), stamp()
    conn.execute(
        """INSERT INTO cloud_file(id,drive_id,fid,transfer_id,original_path,path,size,pickcode,
           ownership,state,identity_json,observed_at) VALUES(?,?,?,?,?,?,?,?,?,'delivered',?,?)""",
        (
            file_id,
            drive_id,
            fid,
            facts.get("transfer"),
            facts.get("original", path),
            path,
            size,
            pickcode,
            cmd.ownership,
            json.dumps(before["identity"], sort_keys=True),
            now,
        ),
    )
    conn.execute("INSERT INTO cloud_file_reference VALUES(?,'asset',?,1)", (file_id, cmd.versionId))
    if facts.get("transfer"):
        conn.execute(
            "INSERT INTO cloud_file_reference VALUES(?,'transfer',?,0)",
            (file_id, facts["transfer"]),
        )
    observation = dict(
        facts,
        asset=key,
        version=cmd.versionId,
        operation=cmd.operationId,
        ownership=cmd.ownership,
        sha256=before["digest"],
        cid=cid,
        fid=fid,
        size=size,
    )
    conn.execute(
        "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
        (file_id, path, json.dumps(observation, sort_keys=True), now),
    )
    return {"id": file_id, "ownership": cmd.ownership}

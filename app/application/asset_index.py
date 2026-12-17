"""Resolve one signed historical asset without walking the drive or inferring deletion rights."""

import json
import os
from hashlib import sha256
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.application.acquisition import stamp
from app.application.replacement import require
from app.file_work import filesystem_work
from app.repositories import write_transaction
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.local_media import LocalMediaWrites
from app.services.strm import parse_signed_redirect_url


def pointer(conn, config, key, version):
    root = require(LocalMediaWrites(conn, config).root)
    record = require(
        conn.execute(
            """SELECT a.path,v.observation_json FROM media_asset a
        JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
        WHERE a.id=? AND a.root_id=? AND a.current_version_id=? AND a.state='present'""",
            (key, root["id"], version),
        ).fetchone()
    )
    obs = json.loads(record["observation_json"])
    require(obs.get("identity") and obs["status"] == "verified")
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, root)
        raw = reader.read(record["path"], 65536).data
    require(sha256(raw).hexdigest() == obs["sha256"])
    return require(parse_signed_redirect_url(raw.decode("utf-8-sig"))), obs["identity"]


async def index(engine, key, version):
    require(os.getenv("AUTOMEDIA_PAUSE_INDEX") != "1")
    conn = engine.conn

    async def read():
        return await filesystem_work(
            conn, lambda: None, lambda own, stop: pointer(own, engine.config, key, version)
        )

    target, identity = await read()
    path, pc, drive = target
    _, client = engine.drive(drive)
    rows = await client.list(
        str(PurePosixPath(path).parent), strict=True, fresh=True, max_items=20001
    )
    matches = [
        r
        for r in rows
        if r.path == path and not r.is_directory and r.pickcode == pc and r.id and r.size > 0
    ]
    require(len(rows) < 20001 and len(matches) == 1 and await read() == (target, identity))
    file = matches[0]
    with write_transaction(conn):
        require(
            conn.execute(
                "SELECT 1 FROM media_asset WHERE id=? AND current_version_id=? AND state='present'",
                (key, version),
            ).fetchone()
        )
        prior = conn.execute(
            "SELECT * FROM cloud_file WHERE drive_id=? AND fid=?", (drive, file.id)
        ).fetchone()
        now = stamp()
        identifier = prior["id"] if prior else str(uuid4())
        if prior:
            require(
                (prior["size"], prior["pickcode"], prior["path"]) == (file.size, pc, path)
                and prior["state"] in ("organized", "delivered")
            )
            require(not prior["identity_json"] or json.loads(prior["identity_json"]) == identity)
            conn.execute(
                "UPDATE cloud_file SET state='delivered',identity_json=?,observed_at=? WHERE id=?",
                (json.dumps(identity, sort_keys=True), now, identifier),
            )
        else:
            conn.execute(
                "INSERT INTO cloud_file VALUES(?,?,?,NULL,?,?,?,?,'unknown','delivered',?,?)",
                (
                    identifier,
                    drive,
                    file.id,
                    path,
                    path,
                    file.size,
                    pc,
                    json.dumps(identity, sort_keys=True),
                    now,
                ),
            )
        require(
            not conn.execute(
                """SELECT 1 FROM cloud_file_reference WHERE kind='asset' AND owner=? AND active=1 AND file_id!=?""",
                (version, identifier),
            ).fetchone()
        )
        conn.execute(
            "INSERT INTO cloud_file_reference VALUES(?,'asset',?,1) ON CONFLICT DO UPDATE SET active=1",
            (identifier, version),
        )
        conn.execute(
            "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
            (
                identifier,
                path,
                json.dumps(dict(version=version, source="signed_strm", size=file.size)),
                now,
            ),
        )
    return {"state": "verified", "id": identifier}

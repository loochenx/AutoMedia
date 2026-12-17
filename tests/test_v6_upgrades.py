import asyncio
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application import replacement, upgrades
from app.db import Database
from app.repositories import write_transaction
from app.routes.resource_management import create_router
from app.services import strm
from app.services.filesystem_catalog.binding import register_binding
from app.services.filesystem_catalog.store import CatalogStore
from app.services.pan115 import CloudFile

POLICY = dict(kind="movie", tmdbId=13, resolution=2160)


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ("1080p.SDR", "2160p.SDR", "upgrade"),
        ("1080p.HDR", "2160p.SDR", "incompatible"),
        ("1080p.HDR", "2160p", "unknown"),
        ("1080p.10bit", "2160p.8bit", "downgrade"),
        ("1080p", "1080p", "unchanged"),
        ("1080p.HDR", "2160p.DV", "incompatible"),
        ("2160p", "2160p", "satisfied"),
        ("unknown", "2160p", "unknown"),
    ],
)
def test_quality(old, new, expected):
    assert (
        upgrades.compare(
            upgrades.Policy(**POLICY), upgrades.specs(old), upgrades.specs(new), new, 9999999999
        )
        == expected
    )


class Drive:
    def __init__(self):
        self.paths = {"1": "/library/A.1080p.mkv", "2": "/temp/A.2160p.mkv"}
        self.calls = []
        self.timeout = False

    async def list(self, path, **kwargs):
        return [
            CloudFile(fid, PurePosixPath(p).name, p, 10, False, pickcode="pc" + fid, parent_id="42")
            for fid, p in self.paths.items()
            if str(PurePosixPath(p).parent) == path
        ]

    async def _get_dir_id(self, path, *, fresh):
        assert fresh
        return "42"

    async def list_bound_directory(self, path, cid, **kwargs):
        return await self.list(path)

    async def rename_file(self, fid, name):
        self.calls.append("rename")
        self.paths[fid] = str(PurePosixPath(self.paths[fid]).with_name(name))

    async def move_file_id(self, fid, cid):
        self.calls.append("move")
        self.paths[fid] = "/library/" + PurePosixPath(self.paths[fid]).name
        if self.timeout:
            raise TimeoutError


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMEDIA_ENABLE_VERIFIED_115_WRITES", "1")
    monkeypatch.setattr(strm, "_signing_key", b"a" * 32)
    conn = sqlite3.connect(tmp_path / "v6.sqlite", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(conn)
    folder = tmp_path / "library"
    folder.mkdir()
    binding = register_binding(folder, initialize_marker=True, mount_confirmed=True)
    root = binding.id
    drive = Drive()
    url = "https://media.example.org"
    payload = strm.build_strm_url(url, drive.paths["1"], "pc1", "d")
    path = folder / "A.strm"
    path.write_text(payload)
    identity = dict(kind="movie", tmdb_id=13, season=None, episode=None)
    obs = dict(
        identity=identity,
        status="verified",
        path=path.name,
        sha256=sha256(payload.encode()).hexdigest(),
    )
    with write_transaction(conn):
        CatalogStore(conn).register(binding)
        conn.execute(
            """INSERT INTO asset_scan(id,root_id,binding_version,base_change_seq,status,started_at,lease_until)
            VALUES('s',?,1,0,'delivery','now','now')""",
            (root,),
        )
        conn.execute(
            """INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id)
            VALUES('a',?,'A.strm','s','s')""",
            (root,),
        )
        conn.execute(
            "INSERT INTO asset_version VALUES('v','a','fp',?,'s','now')", (json.dumps(obs),)
        )
        conn.execute("UPDATE media_asset SET current_version_id='v'")
        for fid, p in drive.paths.items():
            conn.execute(
                "INSERT INTO cloud_file VALUES(?,'d',?,NULL,?,?,10,?,'system',?,?,'now')",
                (
                    fid,
                    fid,
                    p,
                    p,
                    "pc" + fid,
                    "delivered" if fid == "1" else "candidate",
                    json.dumps(identity, sort_keys=True),
                ),
            )
        conn.execute("INSERT INTO cloud_file_reference VALUES('1','asset','v',1)")
    engine = SimpleNamespace(
        conn=conn,
        config=SimpleNamespace(
            inventory=dict(source="filesystem", rootId=root, bindingVersion=1),
            localMediaRoot=str(folder),
            redirectBaseURL=url,
        ),
        drive=lambda _: ({}, drive),
    )
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
    with TestClient(app) as client:
        yield conn, engine, drive, path, client
    conn.close()


def cmd(version=0, **kw):
    return dict(operationId=str(uuid4()), version=version, **kw)


def authorize(client):
    body = cmd(policy=POLICY)
    r = client.post("/upgrade-runs", json=body)
    assert r.status_code == 200, r.text
    assert client.post("/upgrade-runs", json=body).json() == r.json()
    url = "/upgrade-runs/" + r.json()["id"]
    item = client.get(url).json()["items"][0]
    assert item["file_id"] == "2"
    body = cmd(1, items=[dict(id=item["id"], fileId="2", versionId="v")])
    response = client.post(url + "/confirm", json=body)
    assert response.status_code == 202, response.text
    assert client.post(url + "/confirm", json=body).json() == response.json()
    return item["id"]


def test_recover_move_and_reverse(library):
    conn, engine, drive, path, client = library
    original = path.read_bytes()
    key = authorize(client)
    drive.timeout = True
    asyncio.run(replacement.step(engine))
    assert original == path.read_bytes()
    assert drive.calls == ["rename", "move"]
    assert not client.get("/recycle-entries").json()
    assert client.post("/organize-plans/" + key + "/confirm", json=cmd(2)).status_code == 202
    asyncio.run(replacement.step(engine))
    assert drive.calls == ["rename", "move"]
    assert strm.parse_signed_redirect_url(path.read_text()) == (drive.paths["2"], "pc2", "d")
    entry = client.get("/recycle-entries").json()[0]
    committed = conn.execute("SELECT committed_at FROM upgrade_receipt").fetchone()[0]
    assert datetime.fromisoformat(entry["due_at"]) - datetime.fromisoformat(committed) == timedelta(
        days=7
    )
    assert (
        client.post("/recycle-entries/" + entry["id"] + "/restore", json=cmd(1)).status_code == 202
    )
    asyncio.run(replacement.step(engine))
    assert path.read_bytes() == original
    assert conn.execute("SELECT count(*) FROM upgrade_receipt").fetchone()[0] == 2
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_publish_interruption_does_not_rewrite_or_recycle(library, monkeypatch):
    conn, engine, drive, path, client = library
    key = authorize(client)
    with monkeypatch.context() as m:

        def crash(*args):
            raise RuntimeError

        m.setattr(replacement, "commit", crash)
        asyncio.run(replacement.step(engine))
    assert not client.get("/recycle-entries").json()
    assert "pc2" in path.read_text()
    inode = path.stat().st_ino
    assert client.post("/organize-plans/" + key + "/confirm", json=cmd(2)).status_code == 202
    asyncio.run(replacement.step(engine))
    assert path.stat().st_ino == inode and drive.calls == ["rename", "move"]
    assert len(client.get("/recycle-entries").json()) == 1


def test_rule_and_command_fences(library):
    conn, engine, drive, path, client = library
    body = cmd(policy=POLICY, enabled=True)
    result = client.post("/upgrade-rules", json=body)
    assert result.status_code == 200
    assert client.post("/upgrade-rules", json={**body, "enabled": False}).status_code == 409
    url = "/upgrade-rules/" + result.json()["id"]
    upgrades.check_due(conn, engine.config.inventory["rootId"], datetime.now(timezone.utc))
    assert client.get("/reviews").json()[0]["reason"] == "probe_required"
    assert client.patch(url, json=cmd(1, policy=POLICY, enabled=False)).status_code == 200
    assert client.patch(url, json=cmd(1, policy=POLICY, enabled=True)).status_code == 409
    assert not client.get("/reviews").json()
    assert not drive.calls


@pytest.mark.parametrize("outcome", ["success", "referenced", "timeout"])
def test_recycling_guards(library, monkeypatch, outcome):
    from app.application import recycling

    conn, engine, drive, path, client = library
    monkeypatch.setenv("AUTOMEDIA_ENABLE_RECYCLE", "1")
    authorize(client)
    asyncio.run(replacement.step(engine))
    due = datetime.fromisoformat(client.get("/recycle-entries").json()[0]["due_at"])

    async def recycle(fid, parent_cid):
        assert fid == "1" and parent_cid == "42"
        drive.calls.append("recycle")
        drive.paths.pop(fid)
        if outcome == "timeout":
            raise TimeoutError

    drive.delete_file_id = recycle
    assert not asyncio.run(recycling.step(engine, due - timedelta(microseconds=1)))
    if outcome == "referenced":
        with conn:
            conn.execute("INSERT INTO cloud_file_reference VALUES('1','task','other',1)")
    assert asyncio.run(recycling.step(engine, due))
    assert not asyncio.run(recycling.step(engine, due + timedelta(days=1)))
    assert drive.calls.count("recycle") == int(outcome != "referenced")
    assert (
        client.get("/recycle-entries").json()[0]["state"]
        == dict(success="recycled", referenced="review", timeout="uncertain")[outcome]
    )


@pytest.mark.parametrize("pause", ["before", "after", "manual"])
def test_acquisition_separate_from_replacement(library, monkeypatch, pause):
    from unittest.mock import AsyncMock
    from app.application import upgrade_acquisition
    from app.domain import resource_share_hash

    conn, engine, drive, path, client = library
    monkeypatch.setenv("AUTOMEDIA_ENABLE_UPGRADE_ACQUISITION", "1")
    engine.config.tempDir = "/temp"
    url = "https://115.com/s/example"
    with conn:
        conn.execute("DELETE FROM cloud_file WHERE id='2'")
        conn.execute("UPDATE asset_root SET health='healthy'")
        conn.execute(
            """INSERT INTO resource_item(id,share_hash,share_url,title,normalized_title,first_seen_at,last_seen_at,updated_at)
           VALUES('rs',?,?,'Forrest Gump.2160p','forrest','now','now','now')""",
            (resource_share_hash(url), url),
        )
        conn.execute("""INSERT INTO catalog_media(id,tmdb_id,media_kind,title,normalized_title,created_at,updated_at)
           VALUES('media',13,'movie','Forrest Gump','forrest','now','now')""")
        conn.execute("""INSERT INTO resource_media_binding(id,resource_id,media_id,match_state,match_source,created_at,updated_at)
           VALUES('bind','rs','media','confirmed','manual','now','now')""")
        conn.execute("INSERT INTO resource_episode_coverage VALUES('bind',0,0,'movie','now')")
    if pause == "manual":
        run = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()["id"]
        route = "/upgrade-runs/" + run
        item = client.get(route).json()["items"][0]
        assert item["signature"]
        assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 0
        body = cmd(1, items={item["id"]: item["signature"]})
        result = client.post(route + "/acquire", json=body)
        assert result.status_code == 202, result.text
        assert client.post(route + "/acquire", json=body).json() == result.json()
    else:
        rule = client.post("/upgrade-rules", json=cmd(policy=POLICY, enabled=True)).json()["id"]
        upgrades.check_due(
            conn, engine.config.inventory["rootId"], datetime.now(timezone.utc), engine.config
        )
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 1
    name = "Forrest Gump.2160p.mkv"
    drive.walk_share = AsyncMock(
        return_value=dict(truncated=None, files=[dict(name=name, size=10)])
    )
    drive.share_root_file_ids = AsyncMock(return_value=["77"])
    drive.ensure_dir_id = AsyncMock(return_value="42")

    async def lost(url, path, **kw):
        drive.paths["3"] = path + "/" + name
        raise TimeoutError

    drive.offload = AsyncMock(side_effect=lost)
    drive.share_receive_status = AsyncMock(return_value=dict(state="not_found"))

    def stop():
        assert (
            client.patch(
                "/upgrade-rules/" + rule, json=cmd(1, policy=POLICY, enabled=False)
            ).status_code
            == 200
        )

    if pause == "before":
        stop()
    now = datetime.now(timezone.utc)
    assert asyncio.run(upgrade_acquisition.step(engine, now))
    if pause == "before":
        drive.offload.assert_not_awaited()
        return
    drive.offload.assert_awaited_once()
    if pause == "after":
        stop()
    for n in (31, 62):
        assert asyncio.run(upgrade_acquisition.step(engine, now + timedelta(seconds=n)))
    drive.offload.assert_awaited_once()
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "completed"
    assert conn.execute("SELECT state FROM cloud_file WHERE fid='3'").fetchone()[0] == "candidate"
    assert not conn.execute("SELECT 1 FROM upgrade_receipt").fetchone()
    assert not conn.execute("SELECT 1 FROM pipeline_task").fetchone()


@pytest.mark.parametrize("outcome", ["verified", "missing", "downgrade", "cancelled"])
def test_auto_switch_requires_fresh_track_evidence(library, monkeypatch, outcome):
    from app.application import upgrade_probe

    conn, engine, drive, path, client = library
    with conn:
        conn.execute("UPDATE asset_root SET health='healthy'")
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_UPGRADE", "1")
    rule = client.post("/upgrade-rules", json=cmd(policy=POLICY, enabled=True)).json()["id"]
    upgrades.check_due(
        conn, engine.config.inventory["rootId"], datetime.now(timezone.utc), engine.config
    )
    original = drive.list

    async def measured(*args, **kwargs):
        rows = await original(*args, **kwargs)
        for f in rows:
            if outcome != "missing":
                f.media_specs = dict(
                    resolution=1080 if f.id == "1" else 2160,
                    depth=10,
                    dynamic="SDR" if f.id == "2" and outcome == "downgrade" else "HDR",
                )
        return rows

    drive.list = measured
    assert asyncio.run(upgrade_probe.step(engine))
    if outcome == "cancelled":
        assert (
            client.patch(
                "/upgrade-rules/" + rule, json=cmd(1, policy=POLICY, enabled=False)
            ).status_code
            == 200
        )
    asyncio.run(replacement.step(engine))
    assert bool(drive.calls) == (outcome == "verified")
    assert ("pc2" in path.read_text()) == (outcome == "verified")
    assert bool(client.get("/recycle-entries").json()) == (outcome == "verified")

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
    monkeypatch.setattr(strm.AppPaths, "STRM_KEY", tmp_path / "strm-sign.key")
    strm.AppPaths.STRM_KEY.write_bytes(b"a" * 32)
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
    run = conn.execute("SELECT run_id FROM upgrade_item WHERE id=?", (key,)).fetchone()[0]
    delivery = client.get("/upgrade-runs/" + run).json()["items"][0]["deliveries"][0]
    assert (delivery["isCurrent"], delivery["oldOwnership"], delivery["protectedUntil"]) == (1, "system", entry["due_at"])
    committed = conn.execute("SELECT committed_at FROM upgrade_receipt").fetchone()[0]
    assert datetime.fromisoformat(entry["due_at"]) - datetime.fromisoformat(committed) == timedelta(
        days=7
    )
    assert (
        client.post("/recycle-entries/" + entry["id"] + "/restore", json=cmd(1)).status_code == 202
    )
    asyncio.run(replacement.step(engine))
    assert path.read_bytes() == original
    previous = client.get("/upgrade-runs/" + run).json()["items"][0]["deliveries"][0]
    assert previous["isCurrent"] == 0 and previous["oldFileState"] == "restored"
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


def test_scheduled_rule_reuses_unchanged_review_and_supersedes_changed_preview(library):
    conn, engine, drive, _, client = library
    rules = client.post("/upgrade-rules", json=cmd(policy=POLICY, enabled=True)).json()
    t = datetime.now(timezone.utc) + timedelta(seconds=2)
    root = engine.config.inventory["rootId"]
    upgrades.check_due(conn, root, t)
    original = client.get("/reviews").json()
    assert len(original) == 1 and original[0]["reason"] == "probe_required"
    upgrades.check_due(conn, root, t + timedelta(days=1))
    assert client.get("/reviews").json() == original
    assert len(client.get("/upgrade-runs").json()) == 1
    with write_transaction(conn):
        conn.execute("UPDATE cloud_file SET state='missing' WHERE id='2'")
    t += timedelta(days=3)
    upgrades.check_due(conn, root, t)
    assert not client.get("/reviews").json()
    assert {run["state"] for run in client.get("/upgrade-runs").json()} == {"preview", "superseded"}
    assert client.get("/upgrade-rules").json()[0]["id"] == rules["id"]
    assert not drive.calls


def test_manual_preview_freezes_a_real_alternative_and_rejects_replaced_file(library):
    conn, _, drive, _, client = library
    with write_transaction(conn):
        conn.execute(
            """INSERT INTO cloud_file
               SELECT '3',drive_id,'3',NULL,'/temp/B.2160p.mkv','/temp/B.2160p.mkv',
                      9,'pc3',ownership,state,identity_json,observed_at
                 FROM cloud_file WHERE id='2'""",
        )
    created = client.post("/upgrade-runs", json=cmd(policy=POLICY))
    url = "/upgrade-runs/" + created.json()["id"]
    response = client.get(url)
    item, = response.json()["items"]
    assert item["current"]["specs"]["resolution"] == 1080
    assert [option["fileId"] for option in item["options"]] == ["2", "3"]
    assert {option["evidence"] for option in item["options"]} == {"filename_only"}
    assert all("pc3" not in json.dumps(option) for option in item["options"])

    with write_transaction(conn):
        conn.execute("UPDATE cloud_file SET pickcode='changed' WHERE id='2'")
    for other in ("not-previewed", "2"):
        rejected = client.post(url + "/confirm", json=cmd(
            1, items=[dict(id=item["id"], fileId=other, versionId="v")],
        ))
        assert rejected.status_code == 409
        assert client.get(url).json()["state"] == "preview"
    accepted = client.post(url + "/confirm", json=cmd(
        1, items=[dict(id=item["id"], fileId="3", versionId="v")],
    ))
    assert accepted.status_code == 202, accepted.text
    assert client.get(url).json()["items"][0]["file_id"] == "3"
    assert not drive.calls  # confirmation queues a plan; it doesn't touch 115


@pytest.mark.parametrize(("ownership", "allow"), [
    ("user", False), ("user", True), ("unknown", True), ("external", True),
])
def test_manual_upgrade_requires_explicit_user_owned_consent(library, ownership, allow):
    conn, _, drive, _, client = library
    with write_transaction(conn):
        conn.execute("UPDATE cloud_file SET ownership=? WHERE id='1'", (ownership,))
    created = client.post("/upgrade-runs", json=cmd(policy=POLICY))
    url = "/upgrade-runs/" + created.json()["id"]
    item, = client.get(url).json()["items"]
    response = client.post(url + "/confirm", json=cmd(
        1, items=[dict(id=item["id"], fileId="2", versionId="v", confirmOwned=allow)],
    ))
    assert response.status_code == (202 if ownership == "user" and allow else 409)
    assert not drive.calls


def test_manual_catalog_discovery_does_not_expose_provider_credentials_or_start_acquisition(library):
    from app.resource_catalog import ResourceCatalog

    conn, _, drive, _, client = library
    catalog = ResourceCatalog(conn)
    url = "https://115.com/s/mock-share-secret?password=xyz1"
    resource, _ = catalog.ingest("telegram", "测试电影 (2020) 2160p SDR", url)
    catalog.bind_resource_to_media(resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01")
    created = client.post("/upgrade-runs", json=cmd(policy=POLICY))
    preview = "/upgrade-runs/" + created.json()["id"]
    item, = client.get(preview).json()["items"]
    response = client.get(preview + f"/items/{item['id']}/catalog-candidates")
    assert response.status_code == 200, response.text
    candidate, = response.json()["items"]
    assert candidate["evidence"] == "catalog_title_only"
    assert candidate["specs"]["resolution"] == 2160
    assert "mock-share-secret" not in response.text and "xyz1" not in response.text
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not conn.execute("SELECT 1 FROM resource_fetch_job").fetchone()
    assert not drive.calls


@pytest.fixture
def acquisition_scope(library):
    from app.resource_catalog import ResourceCatalog

    conn, _, _, _, client = library
    catalog = ResourceCatalog(conn)
    url = "https://115.com/s/mock-share-secret?password=xyz1"
    resource, _ = catalog.ingest("telegram", "测试电影 (2020) 2160p SDR", url)
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01",
    )
    r = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()
    record = client.get("/upgrade-runs/" + r["id"]).json()
    conn.execute("INSERT INTO cloud_drive_instance VALUES('d','模拟','pan115',1,'now')")
    conn.commit()
    return library, (record["root_id"], r["id"], record["items"][0]["id"], resource)


def test_acquisition_consent_is_separate_and_single_use(acquisition_scope):
    from app.application import acquisition, upgrade_acquisition as upgrade

    (conn, _, drive, path, _), scope = acquisition_scope
    original = path.read_bytes()
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    proof = upgrade.preview(conn, *scope, selected)
    with pytest.raises(ValueError, match="文件范围"):
        upgrade.authorize(conn, *scope, upgrade.ShareFile("124", selected.name, 200), proof, "/temp")
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    key = upgrade.authorize(conn, *scope, selected, proof, "/temp")
    with pytest.raises(ValueError, match="已有获取记录"):
        upgrade.authorize(conn, *scope, selected, proof, "/different")
    with pytest.raises(ValueError, match="目录证明"):
        upgrade.consume(conn, key, selected)
    now = acquisition.stamp()
    conn.execute(
        "INSERT INTO transfer_target_binding VALUES(?,?,?,?,?,?,?)",
        (key, "d", "/洗版候选/temp", acquisition.batch_path("/洗版候选/temp", key),
         "42", json.dumps([[selected.name, selected.size]]), now),
    )
    conn.commit()
    assert upgrade.consume(conn, key, selected)[2] == "42"
    with pytest.raises(ValueError, match="已消耗"):
        upgrade.consume(conn, key, selected)
    assert conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "observe_only"
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "submitting"
    assert not conn.execute("SELECT 1 FROM transfer_job_task").fetchone()
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    assert path.read_bytes() == original and not drive.calls


def test_stale_asset_and_original_unconfirmed_block_acquisition(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade
    from app.domain import resource_url_hash, resource_share_hash

    (conn, _, drive, _, _), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    proof = upgrade.preview(conn, *scope, selected)
    with write_transaction(conn):
        conn.execute("UPDATE media_asset SET path='Changed.strm'")
    with pytest.raises(ValueError, match="在库版本"):
        upgrade.authorize(conn, *scope, selected, proof, "/temp")
    with write_transaction(conn):
        conn.execute("UPDATE media_asset SET path='A.strm'")
        legacy_url = "https://115.com/s/mock-share-secret?password=other"
        conn.execute(
            """INSERT INTO transfer_job(id,url,url_hash,share_hash,drive_id,target_dir,transfer_type,
               state,submitted_at,created_at,updated_at)
               VALUES('old',?,?,?,'d','/legacy','share','failed','now','now','now')""",
            (legacy_url, resource_url_hash(legacy_url), resource_share_hash(legacy_url)),
        )
    with pytest.raises(ValueError, match="核对原结果"):
        upgrade.authorize(conn, *scope, selected, proof, "/temp")
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM upgrade_acquisition").fetchone()
    assert not drive.calls


@pytest.mark.parametrize("lost_response", [False, True])
def test_independent_acquisition_only_adds_candidate(acquisition_scope, lost_response):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, _, path, client), scope = acquisition_scope
    before = path.read_bytes()
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)

    class Provider:
        count = 0
        matches = True
        ready = False
        location = ""

        async def walk_share(self, url, **kwargs):
            return {"files": [{
                "fileId": selected.fid, "name": selected.name, "size": selected.size, "parents": [],
            }], "truncated": None}

        async def ensure_dir_id(self, path):
            self.location = path
            return "42"

        async def list_bound_directory(self, path, cid, **kwargs):
            assert cid == "42" and path == self.location
            if not self.ready:
                return []
            return [CloudFile(
                "obtained", selected.name, path + "/" + selected.name, selected.size,
                False, pickcode="evidence", parent_id=cid,
            )]

        async def offload(self, url, path, target_cid, file_ids):
            self.count += 1
            assert self.count == 1 and file_ids == [selected.fid]
            assert path == self.location and target_cid == "42"
            if lost_response:
                raise TimeoutError()
            return {"type": "share", "target_cid": "42", "provider_receive_id": "receipt"}

        async def share_receive_status(self, code, cid, **kwargs):
            assert code == "mock-share-secret" and cid == "42" and kwargs["exact_request"]
            if lost_response or not self.ready:
                return {"state": "not_found"}
            return {"state": "completed", "found": True, "providerReceiveId": "receipt"}

    p = Provider()
    key = upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    if lost_response:
        with pytest.raises(TimeoutError):
            asyncio.run(upgrade.advance(conn, key, p))
    else:
        assert asyncio.run(upgrade.advance(conn, key, p)) == "observe_only"
    assert asyncio.run(upgrade.advance(conn, key, p)) == "observe_only"
    assert not conn.execute("SELECT 1 FROM cloud_file WHERE transfer_id=?", (key,)).fetchone()
    p.ready = True
    if lost_response:
        assert asyncio.run(upgrade.advance(conn, key, p)) == "observe_only"
        assert asyncio.run(upgrade.advance(conn, key, p)) == "observe_only"
        assert not conn.execute("SELECT 1 FROM cloud_file WHERE transfer_id=?", (key,)).fetchone()
        with conn:
            conn.execute("UPDATE transfer_job SET last_checked_at='2020-01-01T00:00:00+00:00' WHERE id=?", (key,))
    assert asyncio.run(upgrade.advance(conn, key, p)) == "candidate"
    assert asyncio.run(upgrade.advance(conn, key, p)) == "candidate"
    assert p.count == 1
    file = conn.execute("SELECT * FROM cloud_file WHERE transfer_id=?", (key,)).fetchone()
    assert file["state"] == "candidate" and json.loads(file["identity_json"])["tmdb_id"] == 13
    assert path.read_bytes() == before
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    assert not conn.execute("SELECT 1 FROM transfer_job_task").fetchone()
    created = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()
    new_item, = client.get("/upgrade-runs/" + created["id"]).json()["items"]
    assert file["id"] in {f["fileId"] for f in new_item["options"]}


def test_acquisition_stops_if_manifest_grew_after_approval(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, _, _, _), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)

    class ChangedShare:
        async def walk_share(self, url, **kwargs):
            return {"files": [
                {"fileId": selected.fid, "name": selected.name, "size": selected.size, "parents": []},
                {"fileId": "other", "name": "Other.Movie.mkv", "size": 200, "parents": []},
            ], "truncated": None}

    key = upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    assert asyncio.run(upgrade.advance(conn, key, ChangedShare())) == "blocked"
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "cancelled"
    assert not conn.execute("SELECT 1 FROM transfer_target_binding").fetchone()


@pytest.mark.parametrize("name", ["测试电影2.2020.2160p.mkv", "测试电影.2019.2160p.mkv", "测试电影.2160p.mkv"])
def test_acquisition_requires_exact_film_title_and_year(acquisition_scope, name):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, _, _, _), scope = acquisition_scope
    with pytest.raises(ValueError, match="作品或年份"):
        upgrade.preview(conn, *scope, upgrade.ShareFile("123", name, 200))
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_confirm_requires_server_preview_and_consumes_it_in_same_transaction(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, _, _, _), scope = acquisition_scope
    root, run, item, _ = scope

    class ReadOnlyShare:
        async def walk_share(self, url, **kwargs):
            return {"files": [
                {"fileId": "private-id", "name": "测试电影.2020.2160p.mkv", "size": 200, "parents": []},
            ], "truncated": None}

    preview = asyncio.run(upgrade.prepare(conn, *scope, "d", ReadOnlyShare()))
    assert preview["size"] == 200 and "private-id" not in json.dumps(preview)
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    with pytest.raises(ValueError, match="预览已失效"):
        upgrade.authorize_prepared(conn, root, run, item, "invented-token", 1, "/temp")
    with pytest.raises(ValueError, match="不属于"):
        upgrade.authorize_prepared(conn, root, run, item, preview["previewId"], 2, "/temp")
    key = upgrade.authorize_prepared(conn, root, run, item, preview["previewId"], 1, "/temp")
    assert conn.execute("SELECT state FROM upgrade_acquisition WHERE id=?", (key,)).fetchone()[0] == "authorized"
    with pytest.raises(ValueError, match="预览已失效"):
        upgrade.authorize_prepared(conn, root, run, item, preview["previewId"], 1, "/temp")


def test_subscription_and_manual_import_cannot_receive_same_pending_wash_source(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade
    from app.pipeline_store import PipelineStore, TransferAlreadySubmittedError

    (conn, _, _, _, _), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    store = PipelineStore(conn)
    for url in ("https://115.com/s/mock-share-secret?password=other",
                "https://115cdn.com/s/mock-share-secret?password=xyz1"):
        with pytest.raises(TransferAlreadySubmittedError, match="洗版获取记录"):
            store.find_or_create_transfer("ordinary", url, "d", "/elsewhere")
        with pytest.raises(TransferAlreadySubmittedError, match="洗版获取记录"):
            store.create_manual_transfer(url, "d", "/manual", ["ordinary"], ["123"])
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 1


def test_api_previews_then_authorizes_once_and_never_accepts_replacement(acquisition_scope):
    (conn, engine, _, path, client), (_, run, item, resource) = acquisition_scope
    original = path.read_bytes()
    class ReadOnlyShare:
        async def walk_share(self, url, **kwargs):
            return {"files": [
                {"fileId": "private-id", "name": "测试电影.2020.2160p.mkv", "size": 200, "parents": []},
            ], "truncated": None}

    engine.config.tempDir = "/pending"
    engine.config.targetDir = "/movie"
    engine.drive = lambda drive: ({}, ReadOnlyShare())
    base = f"/upgrade-runs/{run}/items/{item}/acquisition-"
    preview = client.post(base + "preview", json={"resourceId": resource})
    assert preview.status_code == 200
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    request = cmd(1, previewId=preview.json()["previewId"], confirm=True)
    receipt = f"/upgrade-runs/{run}/acquisition-operations/{request['operationId']}"
    params = {"itemId": item, "version": 1, "previewId": request["previewId"]}
    assert client.get(receipt, params=params).status_code == 404
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert client.post(base + "confirm", json={**request, "confirm": False}).status_code == 422
    confirmed = client.post(base + "confirm", json=request)
    assert confirmed.status_code == 202 and confirmed.json()["state"] == "authorized"
    before = tuple(conn.iterdump())
    engine.drive = lambda _: pytest.fail("receipt must not access the provider")
    assert client.get(receipt, params=params).json() == confirmed.json()
    assert client.get(receipt, params={**params, "version": 2}).status_code == 404
    assert client.get(receipt, params={**params, "previewId": str(uuid4())}).status_code == 404
    assert client.get(receipt, params={**params, "itemId": "unrelated"}).status_code == 404
    assert client.get(receipt, params={k:v for k,v in params.items() if k!="itemId"}).status_code == 404
    assert client.get(receipt.replace(run,"unrelated"), params=params).status_code == 404
    previous_root = engine.config.inventory["rootId"]
    engine.config.inventory["rootId"] = "unrelated"
    assert client.get(receipt, params=params).status_code == 404
    engine.config.inventory["rootId"] = previous_root
    assert tuple(conn.iterdump()) == before
    assert client.post(base + "confirm", json=request).json() == confirmed.json()
    assert client.post(base + "confirm", json={**request, "operationId": str(uuid4())}).status_code == 409
    assert path.read_bytes() == original and not conn.execute("SELECT 1 FROM organize_plan").fetchone()


def test_worker_uses_configured_account_and_throttles_unknown_result(acquisition_scope, monkeypatch):
    from app.application import upgrade_acquisition as upgrade

    (conn, engine, _, _, _), scope = acquisition_scope
    calls = []
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    key = upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/incoming")
    engine.config.tempDir = "/incoming"
    engine.config.targetDir = "/movies"
    engine.drive = lambda drive: (calls.append(drive), object())

    async def interrupted(db, identifier, client):
        assert identifier == key
        calls.append("check")
        raise TimeoutError("private information not logged")

    monkeypatch.setattr(upgrade, "advance", interrupted)
    assert asyncio.run(upgrade.step(engine))
    assert not asyncio.run(upgrade.step(engine))
    assert calls == ["d", "check"]
    assert conn.execute("SELECT next_check_at FROM upgrade_acquisition").fetchone()[0]


def test_replacement_cannot_use_same_plan_while_an_acquisition_is_unresolved(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, drive, path, client), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    _, run, item, _ = scope
    before = path.read_bytes()
    response = client.post(f"/upgrade-runs/{run}/confirm", json=cmd(
        1, items=[dict(id=item, fileId="2", versionId="v")],
    ))
    assert response.status_code == 409
    assert path.read_bytes() == before and not drive.calls
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()


def test_changed_track_evidence_invalidates_previous_wash_preview(library):
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr, media

    conn, _, drive, path, client = library
    before = path.read_bytes()
    r = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()
    uri = "/upgrade-runs/" + r["id"]
    previous, = client.get(uri).json()["items"]
    option, = previous["options"]
    assert option["selectable"] and option["evidence"] == "filename_only"
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    record_inspected_tracks(conn, "2", current_fingerprint(conn, "2"), hdr())
    updated, = client.get(uri).json()["items"]
    assert not updated["options"][0]["selectable"]
    response = client.post(uri + "/confirm", json=cmd(
        1, items=[dict(id=previous["id"], fileId="2", versionId="v")],
    ))
    assert response.status_code == 409 and path.read_bytes() == before and not drive.calls
    latest = client.post("/upgrade-runs", json=cmd(policy={**POLICY, "dynamic":["HDR"]})).json()
    item, = client.get("/upgrade-runs/" + latest["id"]).json()["items"]
    assert item["current"]["evidence"] == "inspected_tracks"
    assert item["options"][0]["evidence"] == "inspected_tracks"
    assert item["options"][0]["selectable"]


def test_automatic_budget_is_opt_in_and_never_retries_same_source(library, monkeypatch):
    from app.application.automatic_upgrade_budget import reserve
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    rule = client.post("/upgrade-rules", json=cmd(policy={**POLICY, "autoAcquire":True}, enabled=True))
    assert rule.status_code == 200, rule.text
    now = datetime.now(timezone.utc)
    upgrades.check_due(conn, root, now)
    item = conn.execute("SELECT id FROM upgrade_item").fetchone()[0]
    old = path.read_bytes()
    monkeypatch.delenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", raising=False)
    with pytest.raises(ValueError, match="未启用"):
        reserve(conn, item, "a"*64, now)
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", "1")
    key = reserve(conn, item, "a"*64, now)
    assert key
    with pytest.raises(ValueError, match="获取预算"):
        reserve(conn, item, "b"*64, now + timedelta(hours=1))
    with pytest.raises(ValueError, match="已尝试"):
        reserve(conn, item, "a"*64, now + timedelta(hours=25))
    assert conn.execute("SELECT COUNT(*) FROM automatic_upgrade_budget").fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert path.read_bytes() == old and not drive.calls


def test_reviews_do_not_list_waiting_acquisitions_until_a_decision_is_needed(acquisition_scope):
    from app.application import upgrade_acquisition as upgrade

    (conn, _, drive, _, client), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    key = upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    assert client.get("/reviews?scope=upgrade").json() == []
    now = datetime.now(timezone.utc)
    with write_transaction(conn):
        conn.execute(
            "UPDATE upgrade_acquisition SET state='observe_only',updated_at=? WHERE id=?",
            ((now - timedelta(hours=23)).isoformat(), key),
        )
    assert client.get("/reviews?scope=upgrade").json() == []
    with write_transaction(conn):
        conn.execute(
            "UPDATE upgrade_acquisition SET updated_at=? WHERE id=?",
            ((now - timedelta(hours=25)).isoformat(), key),
        )
    review, = client.get("/reviews?scope=upgrade").json()
    assert review["category"] == "original_request" and review["run_id"] == scope[1]
    assert not drive.calls
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "pending"


def test_tv_upgrade_ticket_uses_current_confirmed_numbering_and_never_submits_after_revocation(library):
    from app.application import upgrade_acquisition as upgrade
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.numbering_review import approve, preview, revoke
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.source_store import EpisodeSourceStore
    from test_episode_provider_publication import observation
    from test_source_numbering_review import seed

    conn, engine, _, path, client = library
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    resource, statement = seed((conn, series, None, None))[0]
    with write_transaction(conn):
        token = preview(conn, resource, statement)["proposals"][0]["token"]
        approve(conn, resource, statement, token)
        declaration = EpisodeSourceStore(conn).claim(statement)
        episode, = EpisodeResolver(conn).resolve(declaration).targets
        identity = dict(kind="tv", tmdb_id=229192, season=1, episode=31)
        saved = json.loads(conn.execute("SELECT observation_json FROM asset_version WHERE id='v'").fetchone()[0])
        saved["identity"] = identity
        conn.execute("UPDATE asset_version SET observation_json=? WHERE id='v'", (json.dumps(saved),))
        conn.execute("INSERT INTO episode_asset_identity VALUES('v',?,229192,1,31,'now')", (episode,))
        conn.execute("UPDATE cloud_file SET original_path='/library/series.720p.mkv' WHERE id='1'")
        conn.execute("INSERT INTO cloud_drive_instance VALUES('d','模拟','pan115',1,'now')")
    root = engine.config.inventory["rootId"]
    run = client.post("/upgrade-runs", json=cmd(policy=dict(kind="tv", tmdbId=229192, resolution=1080))).json()
    item, = client.get("/upgrade-runs/" + run["id"]).json()["items"]
    prefix = f"/upgrade-runs/{run['id']}/items/{item['id']}"
    found, = client.get(prefix+"/catalog-candidates").json()["items"]
    assert found["canCheckFile"] and found["resourceId"] == resource
    calls = []

    class Share:
        async def walk_share(self, url, **kwargs):
            calls.append("read")
            return {"files":[
                {"fileId":"e31", "name":"[Example-Group][国漫][沧元图 第2季][2026][01][GB][1080P].mkv", "size":100, "parents":[]}
            ]}

    provider = Share()
    ticket = asyncio.run(upgrade.prepare(conn, root, run["id"], item["id"], resource, "d", provider))
    key = upgrade.authorize_prepared(conn, root, run["id"], item["id"], ticket["previewId"], 1, "/pending")
    transfer = conn.execute("SELECT selected_file_ids_json FROM transfer_job WHERE id=?", (key,)).fetchone()
    assert json.loads(transfer[0]) == ["e31"]
    assert not conn.execute("SELECT 1 FROM transfer_job_task").fetchone()
    before = path.read_bytes()
    with write_transaction(conn):
        revoke(conn, 229192, token)
    assert asyncio.run(upgrade.advance(conn, key, provider)) == "blocked"
    assert calls == ["read"] and path.read_bytes() == before


@pytest.mark.parametrize(("mode", "invalidate_after_receive"), [
    ("manual", False), ("manual", True), ("automatic", False), ("automatic", True),
    ("excluded", False), ("revoked", False),
])
def test_forty_episode_group_receives_once_and_maps_each_file_without_playing(
    library, monkeypatch, mode, invalidate_after_receive,
):
    from app.application import upgrade_acquisition as upgrade
    from app.resource_catalog import ResourceCatalog
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.source_store import EpisodeSourceStore
    from app.services.episode_identity.store import EpisodeIdentityStore
    from test_episode_provider_publication import observation
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import media

    conn, engine, _, path, client = library
    root = engine.config.inventory["rootId"]
    catalog = ResourceCatalog(conn)
    resource, origin = catalog.ingest("rss", "沧元图 S01E01-E40 2160p", "https://115.com/s/forty-packet")
    catalog.bind_resource_to_media(
        resource, tmdb_id=229192, media_kind="tv", title="沧元图",
        season=1, episodes=list(range(1,41)), coverage_kind="episode",
    )
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn,229192)
        series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
        source = EpisodeSourceStore(conn)
        statement, = source.prepare(origin,series)
        resolver = EpisodeResolver(conn)
        resolved = resolver.resolve(source.claim(statement))
        assert len(resolved.targets)==40
        EpisodeIdentityStore(conn).record_resolution(resolved,confirmed_by="resolver")
        conn.execute("INSERT INTO cloud_drive_instance VALUES('d','模拟','pan115',1,'now')")
        for match in resolved.matches:
            n = match.output.episode
            asset, version, file = f"asset-{n}", f"version-{n}", f"original-{n}"
            name = f"沧元图.S01E{n:02}.720p.mkv"
            identity = dict(kind="tv",tmdb_id=229192,season=1,episode=n)
            conn.execute(
                """INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id)
                   VALUES(?,?,?,'s','s')""", (asset,root,name+".strm"),
            )
            conn.execute("INSERT INTO asset_version VALUES(?,?,?,?,'s','now')",
                         (version,asset,"fingerprint",json.dumps(dict(identity=identity,status="verified"))))
            conn.execute("UPDATE media_asset SET current_version_id=? WHERE id=?", (version,asset))
            conn.execute("""INSERT INTO cloud_file VALUES(?,'d',?,NULL,?,?,10,'pick','system','delivered',?,'now')""",
                         (file,file,"/library/"+name,"/library/"+name,json.dumps(identity,sort_keys=True)))
            conn.execute("INSERT INTO cloud_file_reference VALUES(?,'asset',?,1)",(file,version))
            conn.execute("INSERT INTO episode_asset_identity VALUES(?,?,229192,1,?,'now')",
                         (version,match.episode_ids[0],n))
    policy = dict(kind="tv", tmdbId=229192, resolution=2160)
    if mode == "manual":
        run = client.post("/upgrade-runs", json=cmd(policy=policy)).json()
    else:
        conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
        conn.commit()
        for n in range(1, 41):
            fid = f"original-{n}"
            record_inspected_tracks(conn, fid, current_fingerprint(conn, fid), media(1280, 720))
        policy.update(autoAcquire=True)
        if mode == "excluded":
            policy["excludeEpisodes"] = ["S01E40"]
        rule = client.post("/upgrade-rules", json=cmd(policy=policy, enabled=True))
        assert rule.status_code == 200, rule.text
        upgrades.check_due(conn, root, datetime.now(timezone.utc))
        run = {"id": conn.execute("SELECT id FROM upgrade_run WHERE rule_id IS NOT NULL").fetchone()[0]}
        monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", "1")
    items = client.get("/upgrade-runs/"+run["id"]).json()["items"]
    expected = 39 if mode == "excluded" else 40
    assert len(items) == expected
    ready = [{"fileId":f"s-{n}", "name":f"沧元图.S01E{n:02}.2160p.mkv", "size":100+n,"parents":[]} for n in range(1,41)]

    class Provider:
        did_submit = False
        reads = 0
        writes = 0

        async def walk_share(self, url, **kwargs):
            self.reads += 1
            return {"files":ready}

        async def ensure_dir_id(self, path):
            return "42"

        async def list_bound_directory(self, path, cid, **kwargs):
            assert cid=="42"
            if not self.did_submit:
                return []
            return [CloudFile(file["fileId"],file["name"],path+"/"+file["name"],file["size"],False,
                              pickcode="receipt-"+file["fileId"],parent_id=cid) for file in ready[:expected]]

        async def offload(self, url, path, target_cid, file_ids):
            self.writes += 1
            assert target_cid=="42" and set(file_ids)=={f["fileId"] for f in ready[:expected]}
            self.did_submit = True
            raise TimeoutError("response lost")

        async def share_receive_status(self, *args, **kwargs):
            assert kwargs["exact_request"] is True
            return {"state":"not_found"}

    provider = Provider()
    current = path.read_bytes()
    engine.config.tempDir="/incoming"
    engine.config.targetDir="/media"
    engine.drive=lambda drive: ({},provider)
    uri="/upgrade-runs/"+run["id"]
    if mode == "manual":
        (group,) = client.get(uri+"/acquisition-groups").json()
        assert group["count"]==40 and provider.reads==0
        lookup=client.post(uri+"/acquisition-group-preview",json={"groupId":group["id"]})
        assert lookup.status_code==200, lookup.text
        ticket=lookup.json()
        assert len(ticket["items"])==40 and provider.reads==1
        assert "s-1" not in json.dumps(ticket) and not conn.execute("SELECT 1 FROM transfer_job").fetchone()
        body=cmd(1,previewId=ticket["previewId"],confirm=True)
        approved=client.post(uri+"/acquisition-group-confirm",json=body)
        assert approved.status_code==202,approved.text
        receipt = uri+"/acquisition-operations/"+body["operationId"]
        lookup_params = {"version": 1, "previewId": ticket["previewId"]}
        assert client.get(receipt, params=lookup_params).json()==approved.json()
        assert client.get(receipt, params={**lookup_params,"itemId":ticket["items"][0]["itemId"]}).status_code==404
        assert client.get(receipt, params={**lookup_params,"previewId":str(uuid4())}).status_code==404
        assert provider.reads==1 and provider.writes==0
        assert client.post(uri+"/acquisition-group-confirm",json=body).json()==approved.json()
        key=approved.json()["id"]
        assert client.post(uri+"/acquisition-group-confirm",json={**body,"operationId":str(uuid4())}).status_code==409
    else:
        assert asyncio.run(upgrade.step_automatic(engine))
        assert not asyncio.run(upgrade.step_automatic(engine))
        key = conn.execute("SELECT id FROM upgrade_acquisition").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM automatic_upgrade_budget").fetchone()[0] == 1
        assert provider.reads == 1 and provider.writes == 0
        if mode == "revoked":
            conn.execute("UPDATE upgrade_rule SET enabled=0,version=version+1")
            conn.commit()
            assert asyncio.run(upgrade.advance(conn,key,provider)) == "blocked"
            assert provider.reads == 1 and provider.writes == 0
            assert path.read_bytes() == current
            return
    assert all(i["acquisitions"][0]["state"]=="authorized" for i in client.get(uri).json()["items"])
    with pytest.raises(TimeoutError):
        asyncio.run(upgrade.advance(conn,key,provider))
    if invalidate_after_receive:
        with write_transaction(conn):
            conn.execute("UPDATE media_asset SET path='用户另选了第40集.strm' WHERE id='asset-40'")
    assert asyncio.run(upgrade.advance(conn,key,provider))=="observe_only"
    with conn:
        conn.execute("UPDATE transfer_job SET last_checked_at='2020-01-01T00:00:00+00:00' WHERE id=?", (key,))
    assert asyncio.run(upgrade.advance(conn,key,provider))=="candidate"
    assert asyncio.run(upgrade.advance(conn,key,provider))=="candidate"
    assert provider.reads==2 and provider.writes==1
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0]==1
    assert not conn.execute("SELECT 1 FROM transfer_job_task").fetchone()
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    receipts = conn.execute(
        """SELECT f.identity_json AS identity,m.share_fid AS fid FROM upgrade_acquisition_member m
           JOIN cloud_file f ON f.id=m.cloud_file_id WHERE m.outcome='candidate' AND m.acquisition_id=?""",(key,),
    ).fetchall()
    count = 39 if invalidate_after_receive else expected
    assert {json.loads(r["identity"])["episode"]:r["fid"] for r in receipts}=={n:f"s-{n}" for n in range(1,count+1)}
    members={i["asset_id"]:i["acquisitions"][0]["state"] for i in client.get(uri).json()["items"]}
    if mode == "excluded":
        assert "asset-40" not in members
    else:
        assert members["asset-40"] == ("review" if invalidate_after_receive else "candidate")
    assert path.read_bytes()==current
    transfer=client.get("/transfers/"+key)
    assert transfer.status_code==200, transfer.text
    detail=transfer.json()
    assert detail["summary"] == {
        "files":expected,"subscriptionRequests":0,"subscriptionDelivered":0,
        "upgradeRequests":expected,"upgradeCandidates":count,"upgradeReview":expected-count,
        "upgradeDelivered":0,"truncated":False,
    }
    assert len(detail["upgradeMembers"])==expected
    assert all(not member["receipt_id"] for member in detail["upgradeMembers"])
    assert "receipt-s-" not in transfer.text and "forty-packet" not in transfer.text


def test_track_inspection_queues_only_pinned_assets_and_does_not_replace(library,monkeypatch):
    from app.application import upgrade_track_probe as probe
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from app.job_center.store import JobStore
    from test_v6_verified_media_specs import media

    conn,engine,drive,path,client=library
    before=path.read_bytes()
    run=client.post("/upgrade-runs",json=cmd(policy=POLICY)).json()
    item,=client.get("/upgrade-runs/"+run["id"]).json()["items"]
    uri=f"/upgrade-runs/{run['id']}/items/{item['id']}/inspect-tracks"
    request=cmd(1,candidateFileId="2")
    monkeypatch.delenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES",raising=False)
    assert client.post(uri,json=request).status_code==409
    monkeypatch.setenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES","1")
    monkeypatch.setenv("AUTOMEDIA_MEDIA_HEADER_HOSTS","mock.example")
    assert client.post(uri,json=cmd(1,candidateFileId="different-work")).status_code==409
    accepted=client.post(uri,json=request)
    assert accepted.status_code==202
    assert client.post(uri,json=request).json()==accepted.json()
    assert client.post(uri,json=cmd(1,candidateFileId="2")).json()["deduplicated"]
    key=accepted.json()["jobId"].removeprefix("job:")
    job=JobStore(conn).get(key)
    assert job["kind"]=="upgrade_track_probe"
    assert conn.execute("SELECT count(*) FROM job_run WHERE kind='upgrade_track_probe'").fetchone()[0]==1
    called=[]
    async def inspect(engine,file):
        called.append(file)
        return record_inspected_tracks(engine.conn,file,current_fingerprint(engine.conn,file),media())
    monkeypatch.setattr(probe,"inspect_cloud_file",inspect)
    asyncio.run(probe.execute(engine,job,lambda:None))
    assert called==["1","2"] and not drive.calls
    assert path.read_bytes()==before
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    with write_transaction(conn):
        conn.execute("UPDATE cloud_file SET size=size+1 WHERE id='2'")
    with pytest.raises(ValueError,match="文件已变化"):
        asyncio.run(probe.execute(engine,job,lambda:None))
    assert called==["1","2"]


def test_automatic_replacement_permit_requires_exact_inspected_system_assets(library, monkeypatch):
    from app.application.automatic_replacement import check
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr, media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    before = path.read_bytes()
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    rules = client.post("/upgrade-rules", json=cmd(
        policy={**POLICY, "dynamic": ["HDR"], "autoReplace": True}, enabled=True,
    ))
    assert rules.status_code == 200, rules.text
    record_inspected_tracks(conn, "2", current_fingerprint(conn, "2"), hdr())
    upgrades.check_due(conn, root, datetime.now(timezone.utc))
    item = conn.execute("SELECT id FROM upgrade_item").fetchone()[0]
    monkeypatch.delenv("AUTOMEDIA_ENABLE_AUTO_REPLACE", raising=False)
    with pytest.raises(ValueError):
        check(conn, item)
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE", "1")
    assert check(conn, item)["newFingerprint"] == current_fingerprint(conn, "2")
    for change in (
        "UPDATE upgrade_rule SET version=version+1",
        "UPDATE asset_root SET health='degraded'",
        "UPDATE cloud_file SET ownership='user' WHERE id='1'",
        "UPDATE cloud_file SET size=size+1 WHERE id='2'",
        "INSERT INTO cloud_file_reference VALUES('1','asset','other-owner',1)",
    ):
        conn.execute("SAVEPOINT fence")
        try:
            conn.execute(change)
            with pytest.raises(ValueError):
                check(conn, item)
        finally:
            conn.execute("ROLLBACK TO fence")
            conn.execute("RELEASE fence")
    assert path.read_bytes() == before and not drive.calls
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()


@pytest.mark.parametrize("outcome", ["success", "paused_before", "paused_after_rename", "paused_after_move", "lost_move"])
def test_automatic_replacement_fences_actual_writes(library, monkeypatch, outcome):
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr, media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    before = path.read_bytes()
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    record_inspected_tracks(conn, "2", current_fingerprint(conn, "2"), hdr())
    created = client.post("/upgrade-rules", json=cmd(
        policy={**POLICY, "dynamic": ["HDR"], "autoReplace": True}, enabled=True,
    ))
    assert created.status_code == 200, created.text
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE", "1")
    upgrades.check_due(conn, root, datetime.now(timezone.utc))
    key = conn.execute("SELECT id FROM upgrade_item WHERE state='authorized'").fetchone()[0]

    def pause():
        conn.execute("UPDATE upgrade_rule SET enabled=0,version=version+1")
        conn.commit()

    if outcome == "paused_before":
        pause()
    if outcome == "paused_after_rename":
        rename = drive.rename_file

        async def rename_then_pause(*args):
            await rename(*args)
            pause()

        monkeypatch.setattr(drive, "rename_file", rename_then_pause)
    if outcome == "paused_after_move":
        move = drive.move_file_id

        async def move_then_pause(*args):
            await move(*args)
            pause()

        monkeypatch.setattr(drive, "move_file_id", move_then_pause)
    if outcome == "lost_move":
        drive.timeout = True

    asyncio.run(replacement.step(engine))
    expected = {
        "success": ["rename", "move"], "paused_before": [],
        "paused_after_rename": ["rename"], "paused_after_move": ["rename", "move"],
        "lost_move": ["rename", "move"],
    }[outcome]
    assert drive.calls == expected
    if outcome == "success":
        assert strm.parse_signed_redirect_url(path.read_text()) == (drive.paths["2"], "pc2", "d")
        assert conn.execute("SELECT COUNT(*) FROM upgrade_receipt").fetchone()[0] == 1
    else:
        assert path.read_bytes() == before
        assert not conn.execute("SELECT 1 FROM upgrade_receipt").fetchone()
        assert conn.execute("SELECT state FROM organize_plan").fetchone()[0] == "uncertain"
        assert not asyncio.run(replacement.step(engine))
        assert drive.calls == expected

        if outcome == "lost_move":
            assert client.post("/organize-plans/" + key + "/confirm", json=cmd(2)).status_code == 202
            asyncio.run(replacement.step(engine))
            assert drive.calls == expected
            assert strm.parse_signed_redirect_url(path.read_text()) == (drive.paths["2"], "pc2", "d")


@pytest.mark.parametrize("found", [True, False])
def test_automatic_replacement_only_observes_timed_out_move_once(library, monkeypatch, found):
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr, media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    before = path.read_bytes()
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    for fid, media_info in (("1", media()), ("2", hdr())):
        record_inspected_tracks(conn, fid, current_fingerprint(conn, fid), media_info)
    assert client.post("/upgrade-rules", json=cmd(
        policy={**POLICY, "dynamic": ["HDR"], "autoReplace": True}, enabled=True,
    )).status_code == 200
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE", "1")
    upgrades.check_due(conn, root, datetime.now(timezone.utc))
    stage = drive.paths["2"]
    drive.timeout = True
    assert asyncio.run(replacement.step(engine))
    if not found:
        drive.paths["2"] = stage
    assert path.read_bytes() == before
    assert not asyncio.run(replacement.step(engine))
    conn.execute("UPDATE cloud_operation SET created_at='2020-01-01T00:00:00+00:00'")
    conn.commit()
    assert asyncio.run(replacement.step(engine))
    assert not asyncio.run(replacement.step(engine))
    assert drive.calls == ["rename", "move"]
    if found:
        assert strm.parse_signed_redirect_url(path.read_text()) == (drive.paths["2"], "pc2", "d")
        assert conn.execute("SELECT COUNT(*) FROM upgrade_receipt").fetchone()[0] == 1
    else:
        assert path.read_bytes() == before
        assert conn.execute("SELECT state FROM organize_plan").fetchone()[0] == "uncertain"


@pytest.mark.parametrize("mode", ["verified", "revoked", "ambiguous"])
def test_automatic_acquisition_is_single_use_and_separate_from_replacement(acquisition_scope, monkeypatch, mode):
    from app.application import upgrade_acquisition as upgrade
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from app.resource_catalog import ResourceCatalog
    from test_v6_verified_media_specs import media

    (conn, engine, _, path, client), (root, _, _, resource) = acquisition_scope
    original = path.read_bytes()
    conn.execute("UPDATE cloud_file SET state='protected' WHERE id='2'")
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    if mode == "ambiguous":
        catalog = ResourceCatalog(conn)
        other, _ = catalog.ingest("telegram", "测试电影 (2020) 2160p SDR 第二版",
                                 "https://115.com/s/mock-second-share?password=xyz1")
        catalog.bind_resource_to_media(
            other, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01",
        )
    created = client.post("/upgrade-rules", json=cmd(policy={**POLICY, "autoAcquire": True}, enabled=True))
    assert created.status_code == 200, created.text
    upgrades.check_due(conn, root, datetime.now(timezone.utc))
    run, item = conn.execute("SELECT i.run_id,i.id FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id "
                             "WHERE r.rule_id IS NOT NULL").fetchone()
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", "1")

    class Provider:
        reads = 0
        writes = 0
        path = ""
        present = False

        async def walk_share(self, url, **kwargs):
            self.reads += 1
            return {"files": [{"fileId": "123", "name": "测试电影.2020.2160p.mkv",
                               "size": 200, "parents": []}], "truncated": None}

        async def ensure_dir_id(self, dest):
            self.path = dest
            return "42"

        async def list_bound_directory(self, dest, cid, **kwargs):
            assert dest == self.path and cid == "42"
            return [CloudFile("completed", "测试电影.2020.2160p.mkv", dest + "/测试电影.2020.2160p.mkv",
                              200, False, pickcode="pc", parent_id=cid)] if self.present else []

        async def offload(self, url, dest, target_cid, file_ids):
            self.writes += 1
            assert self.writes == 1 and file_ids == ["123"]
            return {"type": "share", "target_cid": target_cid, "provider_receive_id": "receipt"}

        async def share_receive_status(self, code, cid, **kwargs):
            return {"state": "completed", "found": True, "providerReceiveId": "receipt"}

    provider = Provider()
    def call():
        return upgrade.authorize_single_automatic(conn, root, run, item, "d", provider, "/temp")
    if mode == "ambiguous":
        with pytest.raises(ValueError):
            asyncio.run(call())
        assert provider.reads == provider.writes == 0
        assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
        return
    engine.drive = lambda drive_id: ({}, provider)
    engine.config.tempDir = "/temp"
    engine.config.targetDir = "/library"
    assert asyncio.run(upgrade.step_automatic(engine))
    key = conn.execute("SELECT id FROM upgrade_acquisition WHERE item_id=?", (item,)).fetchone()[0]
    assert not asyncio.run(upgrade.step_automatic(engine))
    assert provider.reads == 1 and not provider.writes
    with pytest.raises(ValueError):
        asyncio.run(call())
    if mode == "revoked":
        conn.execute("UPDATE upgrade_rule SET enabled=0,version=version+1")
        conn.commit()
        assert asyncio.run(upgrade.advance(conn, key, provider)) == "blocked"
        assert provider.reads == 1 and not provider.writes and not provider.path
    else:
        assert asyncio.run(upgrade.advance(conn, key, provider)) == "observe_only"
        provider.present = True
        assert asyncio.run(upgrade.advance(conn, key, provider)) == "candidate"
        assert asyncio.run(upgrade.advance(conn, key, provider)) == "candidate"
        assert provider.writes == 1
    assert path.read_bytes() == original
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM automatic_upgrade_budget").fetchone()[0] == 1


def test_automatic_rule_capabilities_are_opt_in_and_pause_independently(library, monkeypatch):
    *_, client = library
    for key in ("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", "AUTOMEDIA_ENABLE_AUTO_REPLACE"):
        monkeypatch.delenv(key, raising=False)
    endpoint = "/upgrade-capabilities"
    assert client.get(endpoint).json() == {"automaticAcquisition": False, "automaticReplacement": False}
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_ACQUISITION", "1")
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE", "1")
    assert client.get(endpoint).json() == {"automaticAcquisition": True, "automaticReplacement": True}
    monkeypatch.setenv("AUTOMEDIA_PAUSE_ACQUISITION", "1")
    assert client.get(endpoint).json() == {"automaticAcquisition": False, "automaticReplacement": True}
    monkeypatch.setenv("AUTOMEDIA_PAUSE_UPGRADES", "1")
    assert client.get(endpoint).json() == {"automaticAcquisition": False, "automaticReplacement": False}


def test_safe_rule_member_can_queue_without_hiding_a_manual_review(library, monkeypatch):
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr, media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.execute("""INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id)
                    VALUES('user-asset',?,'User.strm','s','s')""", (root,))
    conn.execute("""INSERT INTO asset_version SELECT 'user-version','user-asset',fingerprint,
                    observation_json,scan_id,created_at FROM asset_version WHERE id='v'""")
    conn.execute("UPDATE media_asset SET current_version_id='user-version' WHERE id='user-asset'")
    conn.execute("""INSERT INTO cloud_file SELECT 'user-file',drive_id,'uf',NULL,'/library/User.mkv',
                    '/library/User.mkv',size,'upc','user','delivered',identity_json,observed_at
                    FROM cloud_file WHERE id='1'""")
    conn.execute("INSERT INTO cloud_file_reference VALUES('user-file','asset','user-version',1)")
    conn.commit()
    for fid, spec in (("1", media()), ("2", hdr()), ("user-file", media())):
        record_inspected_tracks(conn, fid, current_fingerprint(conn, fid), spec)
    assert client.post("/upgrade-rules", json=cmd(
        policy={**POLICY,"dynamic":["HDR"],"autoReplace":True},enabled=True,
    )).status_code == 200
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE","1")
    original = path.read_bytes()
    upgrades.check_due(conn, root, datetime.now(timezone.utc))
    facts = conn.execute(
        """SELECT i.asset_id,i.state,i.reason,r.state FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
           ORDER BY i.asset_id""",
    ).fetchall()
    assert [tuple(row) for row in facts] == [
        ("a","authorized","verified_candidate","authorized"), ("user-asset","review","ownership","preview"),
    ]
    assert not drive.calls and path.read_bytes() == original
    assert asyncio.run(replacement.step(engine))
    assert path.read_bytes() != original
    assert conn.execute("SELECT current_version_id FROM media_asset WHERE id='user-asset'").fetchone()[0] == "user-version"
    assert conn.execute("SELECT COUNT(*) FROM upgrade_receipt").fetchone()[0] == 1
    assert conn.execute("SELECT state FROM upgrade_item WHERE asset_id='user-asset'").fetchone()[0] == "review"


@pytest.mark.parametrize("paused_after_first", [False, True])
def test_rule_track_check_is_bounded_read_only_and_replans_only_after_success(library, monkeypatch, paused_after_first):
    from app.application import upgrade_track_probe as probe
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from app.job_center.store import JobStore
    from test_v6_verified_media_specs import hdr, media

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    before = path.read_bytes()
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    configured = client.post("/upgrade-rules", json=cmd(
        policy={**POLICY,"autoReplace":True},enabled=True,
    ))
    assert configured.status_code == 200, configured.text
    rule = configured.json()["id"]
    now = datetime.now(timezone.utc)
    upgrades.check_due(conn, root, now)
    old_next = conn.execute("SELECT next_at FROM upgrade_rule WHERE id=?", (rule,)).fetchone()[0]
    monkeypatch.setenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES","1")
    monkeypatch.setenv("AUTOMEDIA_MEDIA_HEADER_HOSTS","mock.example")
    monkeypatch.delenv("AUTOMEDIA_ENABLE_AUTO_TRACK_PROBES",raising=False)
    assert not probe.enqueue_automatic(conn,root,now)
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_TRACK_PROBES","1")
    assert probe.enqueue_automatic(conn,root,now)
    assert not probe.enqueue_automatic(conn,root,now+timedelta(minutes=1))
    jobid = conn.execute("SELECT id FROM job_run WHERE kind='upgrade_track_probe'").fetchone()[0]
    job = JobStore(conn).get(jobid)
    called = []

    async def read(engine, fid, *, checkpoint):
        checkpoint()
        called.append(fid)
        result = record_inspected_tracks(engine.conn, fid, current_fingerprint(engine.conn,fid),
                                         media() if fid == "1" else hdr())
        if paused_after_first:
            with write_transaction(conn):
                conn.execute("UPDATE upgrade_rule SET enabled=0,version=version+1 WHERE id=?", (rule,))
        return result

    monkeypatch.setattr(probe,"inspect_cloud_file",read)
    if paused_after_first:
        with pytest.raises(ValueError,match="规则已变化"):
            asyncio.run(probe.execute(engine,job,lambda:None))
        assert called == ["1"]
        assert conn.execute("SELECT next_at FROM upgrade_rule WHERE id=?", (rule,)).fetchone()[0] == old_next
    else:
        asyncio.run(probe.execute(engine,job,lambda:None))
        assert called == ["1","2"]
        assert conn.execute("SELECT next_at FROM upgrade_rule WHERE id=?", (rule,)).fetchone()[0] < old_next
    assert not drive.calls and path.read_bytes() == before
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()


def test_automatic_discovery_is_one_work_query_and_revocation_fences_fetch(acquisition_scope,monkeypatch):
    from app.application import upgrade_catalog_search as discover
    from app.job_center.store import JobStore
    from app.resource_catalog import ResourceCatalog
    from app.services.pansou import ResourceHit

    (conn, engine, drive, path, client), (root,*_) = acquisition_scope
    conn.execute("UPDATE cloud_file SET state='protected' WHERE id='2'")
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    engine.config.resourcePrewarmScope="subscriptions"
    engine.config.pansouAPIAddress="http://pansou.invalid"
    created=client.post("/upgrade-rules",json=cmd(policy={**POLICY,"autoAcquire":True},enabled=True))
    assert created.status_code==200,created.text
    rid=created.json()["id"]
    now=datetime.now(timezone.utc)
    upgrades.check_due(conn,root,now)
    monkeypatch.delenv("AUTOMEDIA_ENABLE_AUTO_UPGRADE_SEARCH",raising=False)
    assert not discover.enqueue(conn,engine.config,root,now)
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_UPGRADE_SEARCH","1")
    assert discover.enqueue(conn,engine.config,root,now)
    assert not discover.enqueue(conn,engine.config,root,now+timedelta(minutes=5))
    job=JobStore(conn).acquire()
    assert job["target_id"]=="movie:13" and job["kind"]=="upgrade_catalog_search"
    scope=discover.require_job_scope(conn,engine.config,job)
    before=path.read_bytes()
    got=[]

    async def execute_fetch():
        catalog=ResourceCatalog(conn)
        fetch=catalog.acquire_fetch()
        discover.authorize_fetch(conn,engine.config,fetch)
        got.append((fetch["query_text"],fetch["season"],fetch["provider"]))
        query = catalog.finish_fetch(fetch,"success",1)
        catalog.ingest_pansou(query,[ResourceHit(
            "测试电影待核实变体", "https://115.com/s/synthetic-unmatched", password="abcd",
        )])

    asyncio.run(discover.execute(conn,engine.config,job,lambda:None,execute_fetch))
    assert got==[(scope["title"],0,"pansou")]
    view=client.get("/upgrade-runs/"+scope["run"]).json()["catalogReview"]
    assert view["total"] == 1 and view["needsReview"][0]["title"] == "测试电影待核实变体"
    assert "synthetic-unmatched" not in json.dumps(view) and "abcd" not in json.dumps(view)
    assert not conn.execute("SELECT 1 FROM resource_media_binding WHERE resource_id=?",
                            (view["needsReview"][0]["id"],)).fetchone()
    assert not drive.calls and path.read_bytes()==before
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    with write_transaction(conn):
        conn.execute("UPDATE upgrade_rule SET enabled=0,version=version+1 WHERE id=?",(rid,))
    assert discover.review(conn,root,scope["run"]) is None
    with pytest.raises(ValueError,match="规则或媒体库"):
        discover.authorize_fetch(conn,engine.config,dict(
            reason=discover.FETCH_PREFIX+job["id"],provider="pansou",
            query_text=scope["title"],media_kind="movie",season=0,
        ))


def test_cancel_unstarted_replacement_releases_candidate_without_any_write(library):
    conn, engine, drive, path, client = library
    before = path.read_bytes()
    key = authorize(client)
    endpoint = f"/organize-plans/{key}/cancel"
    command = cmd(1)
    cancelled = client.post(endpoint,json=command)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"
    assert client.post(endpoint,json=command).json() == cancelled.json()
    assert client.post(endpoint,json=cmd(1)).status_code == 409
    assert not asyncio.run(replacement.step(engine))
    assert path.read_bytes() == before and not drive.calls
    assert conn.execute("SELECT state FROM cloud_file WHERE id='2'").fetchone()[0] == "candidate"
    assert conn.execute("SELECT active FROM cloud_file_reference WHERE kind='upgrade'").fetchone()[0] == 0
    assert not conn.execute("SELECT 1 FROM upgrade_receipt").fetchone()


def test_cancel_rejects_a_replacement_after_provider_evidence(library):
    conn, engine, drive, path, client = library
    before = path.read_bytes()
    key = authorize(client)
    drive.timeout = True
    assert asyncio.run(replacement.step(engine))
    assert client.post(f"/organize-plans/{key}/cancel",json=cmd(2)).status_code == 409
    assert path.read_bytes() == before
    assert drive.calls == ["rename","move"]
    assert conn.execute("SELECT active FROM cloud_file_reference WHERE kind='upgrade'").fetchone()[0] == 1


def test_cancelled_automatic_candidate_is_not_requeued_by_same_rule(library,monkeypatch):
    from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
    from test_v6_verified_media_specs import hdr,media

    conn,engine,drive,path,client=library
    root=engine.config.inventory["rootId"]
    conn.execute("UPDATE asset_root SET health='healthy' WHERE id=?", (root,))
    conn.commit()
    for fid,spec in (("1",media()),("2",hdr())):
        record_inspected_tracks(conn,fid,current_fingerprint(conn,fid),spec)
    assert client.post("/upgrade-rules",json=cmd(
        policy={**POLICY,"autoReplace":True,"dynamic":["HDR"]},enabled=True,
    )).status_code == 200
    monkeypatch.setenv("AUTOMEDIA_ENABLE_AUTO_REPLACE","1")
    now=datetime.now(timezone.utc)
    upgrades.check_due(conn,root,now)
    key=conn.execute("SELECT id FROM organize_plan").fetchone()[0]
    assert client.post(f"/organize-plans/{key}/cancel",json=cmd(1)).status_code == 200
    upgrades.check_due(conn,root,now+timedelta(minutes=31))
    assert conn.execute("SELECT COUNT(*) FROM organize_plan").fetchone()[0] == 1
    assert not asyncio.run(replacement.step(engine))
    assert not drive.calls


def historical_asset(conn):
    with conn:
        conn.execute("DELETE FROM cloud_file_reference WHERE file_id='1'")
        conn.execute("DELETE FROM cloud_file WHERE id='1'")
        conn.execute("UPDATE asset_scan SET status='published',finished_at=?", (datetime.now(timezone.utc).isoformat(),))
        conn.execute("UPDATE asset_root SET health='healthy',published_scan_id='s'")


def test_history_personal_binding_never_grants_replacement_or_recycle(library):
    conn, _, drive, path, client = library
    historical_asset(conn)
    original = path.read_bytes()
    asset = client.get("/upgrade-assets").json()[0]
    assert asset["versionId"] == "v" and asset["ownership"] == "unknown"
    body = cmd(asset["bindingVersion"], versionId="v", ownership="user", confirm=True)
    url = "/upgrade-assets/a/bind"
    assert client.post(url, json={**body, "confirm": False}).status_code == 422
    assert client.post(url, json={**body, "ownership": "system"}).status_code == 409
    result = client.post(url, json=body)
    assert result.status_code == 200, result.text
    drive.paths.clear()
    assert client.post(url, json=body).json() == result.json()
    assert client.post(url, json={**body, "ownership": "system"}).status_code == 409
    assert client.get("/upgrade-assets").json()[0]["ownership"] == "user"
    assert path.read_bytes() == original and not drive.calls
    assert conn.execute("SELECT count(*) FROM cloud_file_observation").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM recycle_entry").fetchone()[0] == 0
    run = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()["id"]
    item = client.get("/upgrade-runs/" + run).json()["items"][0]
    choice = dict(id=item["id"], fileId="2", versionId="v")
    assert client.post(f"/upgrade-runs/{run}/confirm", json=cmd(1, items=[choice])).status_code == 409
    assert client.post(f"/upgrade-runs/{run}/confirm", json=cmd(1, items=[dict(choice, confirmOwned=True)])).status_code == 202


@pytest.mark.parametrize("fault", ["signature", "during_read", "key_rotation", "version", "cid", "duplicate", "missing", "stale"])
def test_history_binding_refuses_changed_evidence(library, fault):
    conn, _, drive, path, client = library
    historical_asset(conn)
    listing = drive.list_bound_directory

    async def changed(*args, **kwargs):
        rows = await listing(*args, **kwargs)
        if fault == "key_rotation":
            strm.AppPaths.STRM_KEY.write_bytes(b"b" * 32)
        if fault == "during_read":
            path.write_text("edited")
        if fault == "duplicate":
            return rows + rows
        if fault == "cid":
            rows[0].parent_id = "43"
        return rows

    drive.list_bound_directory = changed
    if fault == "signature":
        path.write_text("unsigned")
    if fault == "missing":
        drive.paths.clear()
    if fault == "stale":
        with conn:
            conn.execute("UPDATE asset_scan SET finished_at='2020-01-01T00:00:00Z'")
    result = client.post("/upgrade-assets/a/bind", json=cmd(
        1, versionId="other" if fault == "version" else "v", ownership="user", confirm=True))
    assert result.status_code == 409
    assert not conn.execute("SELECT * FROM cloud_file_reference").fetchall()
    assert not drive.calls


@pytest.mark.parametrize(
    "scope, selected, season, status",
    [
        ("selected", [], None, 422),
        ("selected", ["a", "a"], None, 422),
        ("selected", ["a", "stale"], None, 409),
        ("selected", ["a"], None, 200),
        ("all", [], None, 200),
        ("all", ["a"], None, 422),
        ("season", [], None, 422),
    ],
)
def test_explicit_preview_never_widens_or_partially_accepts_scope(library, scope, selected, season, status):
    conn, _, drive, _, client = library
    body = cmd(policy={**POLICY, "season": season}, assets=selected, scopeMode=scope)
    response = client.post("/upgrade-runs", json=body)
    assert response.status_code == status, response.text
    assert drive.calls == []
    if status == 200:
        assert client.post("/upgrade-runs", json=body).json() == response.json()
        run = client.get("/upgrade-runs/" + response.json()["id"]).json()
        assert [item["asset_id"] for item in run["items"]] == ["a"]
    else:
        assert client.get("/upgrade-runs").json() == []
        assert conn.execute("SELECT COUNT(*) FROM resource_command").fetchone()[0] == 0


def test_legacy_preview_replays_original_operation_digest(library):
    conn, _, _, _, client = library
    from app.routes.resource_management import Preview

    body = cmd(policy=POLICY, assets=[])
    # The live v6.0.1 client digest excluded any new scope field.
    canonical = Preview.model_validate(body).model_dump_json(exclude={"scopeMode"})
    digest = sha256((f"{library[1].config.inventory['rootId']}/runs" + canonical).encode()).hexdigest()
    response = {"id": "prior-existing-run", "version": 1}
    with write_transaction(conn):
        conn.execute("INSERT INTO resource_command VALUES(?,?,?,?)", (body["operationId"], digest, json.dumps(response), "now"))
    assert client.post("/upgrade-runs", json=body).json() == response
    assert client.post("/upgrade-runs", json={**body, "scopeMode": "all"}).status_code == 409


def test_review_queue_paginates_more_than_200_with_stable_ties(library):
    conn, engine, drive, _, client = library
    root = engine.config.inventory["rootId"]
    with write_transaction(conn):
        for index in range(223):
            run_id = f"review-run-{index:04d}"
            conn.execute(
                "INSERT INTO upgrade_run VALUES(?,?,NULL,NULL,?,'preview',1,?)",
                (run_id, root, json.dumps(POLICY), "2026-12-17T00:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO upgrade_item(id,run_id,asset_id,version_id,state,reason) VALUES(?,?,'a','v','review','ownership')",
                (f"review-item-{index:04d}", run_id),
            )
    assert len(client.get("/reviews?scope=upgrade").json()) == 200
    cursor = None
    collected = []
    for page_number in range(3):
        response = client.get("/reviews/page", params={"limit":100, **({"cursor":cursor} if cursor else {})})
        assert response.status_code == 200, response.text
        payload=response.json()
        assert payload["total"] == 223
        assert len(payload["items"]) == (23 if page_number == 2 else 100)
        assert all(item["item_id"] == item["id"] for item in payload["items"])
        collected.extend(item["id"] for item in payload["items"])
        cursor = payload["nextCursor"]
    assert cursor is None
    assert collected == sorted(set(collected), reverse=True)
    assert len(collected) == 223
    assert client.get("/reviews/page", params={"cursor": "invalid"}).status_code == 400
    assert drive.calls == []


def test_storage_views_filter_before_pagination_without_provider_requests(library):
    _, _, drive, _, client = library
    response = client.get("/storage/resources", params={"view": "files", "limit": 1})
    assert response.status_code == 200, response.text
    first = response.json()
    second = client.get("/storage/resources", params={"view": "files", "limit": 1, "offset": 1}).json()
    assert first["total"] == second["total"] == 2
    assert first["items"][0]["id"] != second["items"][0]["id"]
    visible = client.get("/storage/resources", params={"view": "files", "state": "delivered", "query": "1080p"}).json()
    assert visible["total"] == 1 and visible["items"][0]["references_count"] == 1
    assert client.get("/storage/resources", params={"view": "transfers"}).json() == {"items": [], "total": 0}
    assert client.get("/storage/resources", params={"view": "recycle"}).json() == {"items": [], "total": 0}
    assert drive.calls == []


def test_transfer_history_filters_batch_state_not_receive_phase(library):
    conn, _, drive, _, client = library
    states = ("pending", "submitting", "transferring", "completed", "failed", "cancelled")
    with write_transaction(conn):
        for state in states:
            conn.execute(
                """INSERT INTO transfer_job(id,url,url_hash,drive_id,target_dir,transfer_type,state,receive_phase,created_at,updated_at)
                   VALUES(?, 'https://example.invalid/test', ?, 'd', '/opaque', 'share', ?, 'submitted', '2026-12-24', '2026-12-24')""",
                (state, state, state),
            )
    for state in states:
        result = client.get("/storage/resources", params={"view": "transfers", "state": state})
        assert result.status_code == 200
        assert result.json()["total"] == 1
        assert [item["id"] for item in result.json()["items"]] == [state]
    assert client.get("/storage/resources", params={"view": "transfers", "state": "submitted"}).json()["total"] == 0
    assert drive.calls == []


def test_storage_batches_separate_received_files_from_nas_delivery(library):
    conn, _, drive, _, client = library
    stamp = "2026-12-18"
    with write_transaction(conn):
        conn.execute(
            """INSERT INTO transfer_job(id,url,url_hash,drive_id,target_dir,transfer_type,state,created_at,updated_at)
               VALUES('one','https://example.invalid/test','hash','d','/opaque','share','completed',?,?)""",
            (stamp, stamp),
        )
        conn.execute("UPDATE cloud_file SET transfer_id='one'")
        for suffix in ["A", "B"]:
            conn.execute("INSERT INTO subscription(id,title,tmdb_id,season,kind,created_at) VALUES(?,?,?,1,'tv',?)",
                         ("sub"+suffix, "合成剧"+suffix, ord(suffix), stamp))
            conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,
                            created_at,updated_at) VALUES(?,?,?,'tv',?,1,6,'completed',?,?)""",
                         ("task"+suffix, "sub"+suffix, ord(suffix), "合成剧"+suffix, stamp, stamp))
        conn.execute("INSERT INTO transfer_job_task VALUES('one','taskA')")
    def first():
        response = client.get("/storage/resources", params={"view":"transfers"})
        assert response.status_code == 200, response.text
        return response.json()["items"][0]
    row = first()
    assert (row["work_title"], row["single_season"], row["single_episode"]) == ("合成剧A", 1, 6)
    assert (row["state"],row["files"],row["delivered"]) == ("completed", 2, 0)
    with write_transaction(conn):
        conn.execute("INSERT INTO transfer_job_task VALUES('one','taskB')")
    row = first()
    assert row["work_title"] is None and row["single_episode"] is None
    assert row["files"] == 2 and row["delivered"] == 0
    assert drive.calls == []


def test_unified_inbox_counts_page_and_notification_navigation_share_scope(library):
    conn, engine, drive, _, client = library
    root = engine.config.inventory["rootId"]
    stamp = "2026-12-17T10:00:00+00:00"
    with write_transaction(conn):
        for i in range(207):
            identifier = f"pending-{i:03d}"
            conn.execute("""INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                         VALUES(?,'system','strm_rebuild',?,'manual',?,'failed',?,?)""",
                         (identifier, identifier, identifier, stamp, stamp))
        conn.execute("""INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                     VALUES('auto','system','strm_rebuild','自动重试','scheduler','auto','waiting_retry',?,?)""",
                     (stamp, stamp))
        for run_id, sort_at in [("import-old", "2025"), ("import-new", stamp)]:
            conn.execute("""INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                         VALUES(?,'system','temp_import_run','入库测试','manual',?,'succeeded',?,?)""",
                         (run_id, run_id, sort_at, sort_at))
            conn.execute("""INSERT INTO temp_import_group(run_id,group_id,folder,status)
                         VALUES(?,'g1','需识别的分组','needs_identification')""", (run_id,))
        conn.execute("INSERT INTO upgrade_run VALUES('same-run',?,NULL,NULL,?,'preview',1,?)",
                     (root, json.dumps(POLICY), stamp))
        conn.execute("""INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id)
                     VALUES('b',?,'B.strm','s','s')""",(root,))
        conn.execute("INSERT INTO asset_version VALUES('v2','b','fp2','{}','s','now')")
        conn.execute("UPDATE media_asset SET current_version_id='v2' WHERE id='b'")
        for rid, aid, vid in [("item-1","a","v"), ("item-2","b","v2")]:
            conn.execute("""INSERT INTO upgrade_item(id,run_id,asset_id,version_id,state,reason)
                         VALUES(?,'same-run',?,?,'review','ownership')""",(rid,aid,vid))
    first=client.get("/reviews/inbox",params={"limit":1})
    assert first.status_code==200, first.text
    following=first.json()
    assert following["total"]==210
    observed = []
    while True:
        observed.extend(r["id"] for r in following["items"])
        if not following["nextCursor"]:
            break
        assert following["nextCursor"]==following["items"][-1]["cursor"]
        following=client.get("/reviews/inbox",params={"cursor":following["nextCursor"],"limit":100}).json()
    assert len(observed)==len(set(observed))==210
    assert "import:import-new:g1" in observed
    assert "import:import-old:g1" not in observed and "job:auto" not in observed
    def exact(identifier, scope="all"):
        return client.get("/reviews/inbox",params={"decisionId":identifier,"scope":scope,"limit":1}).json()
    for identifier in ("upgrade:item-1","import:import-new:g1","job:pending-000"):
        hit=exact(identifier)
        assert hit["total"]==1 and hit["nextCursor"] is None
        assert [r["id"] for r in hit["items"]]==[identifier]
    assert exact("job:pending-000","resources")["total"]==0
    assert exact("media:no-such-task")["items"]==[]
    assert client.get("/reviews/inbox",params={"decisionId":"upgrade:item-1","cursor":first.json()["items"][0]["cursor"]}).status_code==400
    resources=client.get("/reviews/inbox",params={"scope":"resources"}).json()
    assert resources["total"]==2
    assert {i["itemId"] for i in resources["items"]}=={"item-1","item-2"}
    assert client.get("/reviews/inbox",params={"scope":"resources","cursor":first.json()["items"][0]["cursor"]}).status_code==400
    with write_transaction(conn):
        conn.execute("UPDATE upgrade_item SET state='cancelled' WHERE id='item-1'")
    assert exact("upgrade:item-1")["total"]==0
    assert client.get("/reviews/inbox",params={"scope":"resources"}).json()["total"]==1
    assert client.get("/reviews/inbox").json()["total"]==209
    with write_transaction(conn):
        conn.execute("""INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                     VALUES('scan-active','system','temp_import_run','刷新中','manual','scan-active','running','2027-01-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')""")
    # A newer unfinished scan must not expose decisions from an older snapshot.
    assert client.get("/reviews/inbox").json()["total"]==208
    assert drive.calls==[]


def test_unified_inbox_keeps_episode_scope_and_hides_resolved_history(library):
    conn, _, drive, _, client = library
    stamp = "2026-12-17T10:00:00+00:00"
    with write_transaction(conn):
        conn.execute("INSERT INTO subscription(id,title,tmdb_id,season,kind,created_at) VALUES('inbox-sub','测试剧',42,1,'tv',?)",(stamp,))
        conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,
                     failure_code,created_at,updated_at) VALUES('inbox-task','inbox-sub',42,'tv','测试剧',1,2,
                     'failed','season_unknown',?,?)""",(stamp,stamp))
    for scope in ["all","resources"]:
        page=client.get("/reviews/inbox",params={"scope":scope}).json()
        assert page["total"]==1
        row=page["items"][0]
        assert (row["id"],row["reason"],row["subscriptionId"],row["season"],row["episode"])==(
            "media:inbox-task","episode_mapping","inbox-sub",1,2)
    with write_transaction(conn):
        conn.execute("UPDATE pipeline_task SET history_hidden_at=? WHERE id='inbox-task'",(stamp,))
    assert client.get("/reviews/inbox").json()["total"]==0
    with write_transaction(conn):
        conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,
                     completion_policy,retryable,failure_code,created_at,updated_at) VALUES('local-write','inbox-sub',42,'tv','测试剧',1,3,
                     'failed','asset_delivery_v1',1,'local_write_failed',?,?)""",(stamp,stamp))
    # A repairable local write failure is actionable, but not a resource identity decision.
    assert client.get("/reviews/inbox").json()["total"]==1
    assert client.get("/reviews/inbox", params={"scope":"resources"}).json()["total"]==0
    assert not drive.calls


def test_rule_check_receipts_follow_exact_check_and_unchanged_evidence(library):
    conn, engine, drive, _, client = library
    root = engine.config.inventory["rootId"]
    rule = client.post("/upgrade-rules", json=cmd(enabled=True, policy=POLICY)).json()["id"]
    route = f"/upgrade-rules/{rule}"
    first = cmd(1)
    created = client.post(route + "/check", json=first)
    assert created.status_code == 202, created.text
    assert client.post(route + "/check", json=first).json() == created.json()
    receipt = route + "/checks/" + first["operationId"]
    assert client.get(receipt).json() == {"state": "scheduled", "runId": None, "executionRunId": None}
    # A later, unrelated manual preview is never substituted for a rule check.
    manual = client.post("/upgrade-runs", json=cmd(policy=POLICY)).json()["id"]
    now = datetime.now(timezone.utc) + timedelta(seconds=2)
    upgrades.check_due(conn, root, now)
    result = client.get(receipt).json()
    assert result["state"] == "checked" and result["runId"] != manual and result["executionRunId"] is None
    assert client.get("/upgrade-runs/" + result["runId"]).json()["rule_id"] == rule
    second = cmd(1)
    client.post(route + "/check", json=second).raise_for_status()
    upgrades.check_due(conn, root, now + timedelta(minutes=1))
    # Same evidence deliberately deduplicates the transient run but BOTH receipts remain readable.
    assert client.get(route + "/checks/" + second["operationId"]).json() == result
    assert len(client.get("/upgrade-runs").json()) == 2
    third = cmd(1)
    client.post(route + "/check", json=third).raise_for_status()
    client.patch(route, json=cmd(1, enabled=False, policy=POLICY)).raise_for_status()
    assert client.get(route + "/checks/" + third["operationId"]).json() == {
        "state": "superseded", "runId": None, "executionRunId": None,
    }
    assert client.get(receipt).json() == result
    assert client.get("/upgrade-rules/other/checks/" + first["operationId"]).status_code == 404
    engine.config.inventory["rootId"] = "unrelated"
    assert client.get(receipt).status_code == 404
    assert not drive.calls


def test_run_history_stable_across_100_and_equal_dates_and_concurrent_insert(library):
    conn, engine, drive, _, client = library
    root = engine.config.inventory["rootId"]
    policy = json.dumps(POLICY)
    rule = client.post("/upgrade-rules", json=cmd(enabled=False, policy=POLICY)).json()["id"]
    sql = "INSERT INTO upgrade_run VALUES(?,?,?,1,?,?,1,?)"
    with conn:
        conn.executemany(sql, [
            (f"r{i:03d}", root, rule if i < 150 else None, policy, "preview" if i % 2 else "cancelled", "same")
            for i in range(173)
        ])
    assert len(client.get("/upgrade-runs").json()) == 100
    api = "/upgrade-runs/page"
    params = {"ruleId": rule, "limit": 27}
    first = client.get(api, params=params).json()
    assert first["total"] == 150 and first["newer"] is None
    assert all(row["tmdbId"] == 13 and row["ruleId"] == rule for row in first["items"])
    ordered = [row["id"] for row in first["items"]]
    with conn:
        conn.execute(sql, ("z-new", root, rule, policy, "preview", "tomorrow"))
    cursor = first["older"]
    while cursor:
        page = client.get(api, params={**params, "edge": cursor}).json()
        assert page["total"] == 151
        if len(ordered) == 27:
            back = client.get(api, params={**params, "edge":page["newer"], "newer":"true"}).json()
            assert [r["id"] for r in back["items"]] == ordered
        ordered.extend(row["id"] for row in page["items"])
        cursor = page["older"]
    assert ordered == [f"r{i:03d}" for i in reversed(range(150))]
    assert client.get(api, params={**params, "state":"cancelled"}).json()["total"] == 75
    assert client.get(api, params={"edge":"bogus"}).status_code == 400
    engine.config.inventory["rootId"] = "unrelated"
    assert client.get(api).json()["total"] == 0 and not drive.calls


def test_recycle_decision_receipt_binds_entry_version_and_root(library, monkeypatch):
    conn, engine, drive, _, client = library
    authorize(client)
    asyncio.run(replacement.step(engine))
    before = list(drive.calls)
    config = engine.config.inventory
    root_id = config["rootId"]
    def items():
        return client.get("/storage/resources", params={"view":"recycle"}).json()["items"]
    entry = items()[0]
    for state in ("protected", "needs_decision", "finished"):
        filtered = client.get("/storage/resources", params={"view":"recycle", "state":state}).json()
        assert filtered["total"] == (1 if state == "protected" else 0)
    assert drive.calls == before
    prefix = "/recycle-entries/" + entry["id"]
    assert entry["canRestore"] and entry["canKeep"] and entry["asset_path"] == "A.strm"
    assert entry["mediaId"] == f"asset:{root_id}:movie:13"
    with monkeypatch.context() as flags:
        flags.setenv("AUTOMEDIA_PAUSE_REPLACEMENTS","1")
        assert items()[0]["canRestore"] is False
        assert items()[0]["canKeep"] is True

    keep = cmd(entry["version"])
    verify = prefix + "/operations/" + keep["operationId"]
    params = {"decision":"keep","version":entry["version"]}
    assert client.get(verify, params=params).json()["result"] is None
    response = client.post(prefix + "/keep",json=keep)
    assert response.status_code == 200
    assert client.post(prefix + "/keep",json=keep).json() == response.json()
    receipt = client.get(verify,params=params).json()
    assert receipt["result"] == response.json() and receipt["entry"]["state"] == "kept"
    assert client.get(verify,params={**params,"version":entry["version"]+1}).status_code == 409
    assert client.get(verify,params={**params,"decision":"restore"}).status_code == 409

    config["rootId"] = "other-library"
    assert items() == [] and client.get("/recycle-entries").json() == []
    assert client.get(verify,params=params).status_code == 404
    config["rootId"] = root_id
    assert drive.calls == before


@pytest.mark.parametrize("condition", ["referenced","metadata_changed","ownership_changed"])
def test_restore_capability_follows_frozen_file_and_current_references(library, condition):
    conn, engine, drive, _, client = library
    authorize(client)
    asyncio.run(replacement.step(engine))
    before = list(drive.calls)
    (key,) = conn.execute("SELECT id FROM recycle_entry").fetchone()
    with conn:
        if condition=="referenced":
            conn.execute("INSERT INTO cloud_file_reference VALUES('1','task','synthetic-other',1)")
        elif condition=="metadata_changed":
            conn.execute("UPDATE cloud_file SET size=size+1 WHERE id='1'")
        else:
            conn.execute("UPDATE cloud_file SET ownership='user' WHERE id='1'")
    entry = client.get("/storage/resources?view=recycle").json()["items"][0]
    assert entry["canKeep"] and not entry["canRestore"]
    assert client.post(f"/recycle-entries/{key}/restore",json=cmd(entry["version"])).status_code==409
    assert conn.execute("SELECT count(*) FROM organize_plan WHERE intent='recovery'").fetchone()[0]==0
    assert drive.calls==before


def test_restore_lookup_only_tracks_exact_recovery_and_completed_state(library):
    conn, engine, drive, path, client = library
    original=path.read_bytes()
    authorize(client)
    asyncio.run(replacement.step(engine))
    entry=client.get("/storage/resources?view=recycle").json()["items"][0]
    prefix="/recycle-entries/"+entry["id"]
    command=cmd(entry["version"])
    accepted=client.post(prefix+"/restore",json=command)
    assert accepted.status_code==202
    assert client.post(prefix+"/restore",json=command).json()==accepted.json()
    lookup=prefix+"/operations/"+command["operationId"]
    params={"decision":"restore","version":entry["version"]}
    receipt=client.get(lookup,params=params).json()
    assert receipt["entry"]["state"]=="restoring" and receipt["result"]==accepted.json()
    assert not receipt["entry"]["canRestore"] and path.read_bytes()!=original
    asyncio.run(replacement.step(engine))
    before=list(drive.calls)
    assert path.read_bytes()==original
    receipt=client.get(lookup,params=params).json()
    assert receipt["entry"]["state"]=="restored" and receipt["result"]==accepted.json()
    assert client.post(prefix+"/restore",json=command).json()==accepted.json()
    assert conn.execute("SELECT count(*) FROM organize_plan WHERE intent='recovery'").fetchone()[0]==1
    assert drive.calls==before


def test_personal_file_review_only_explicit_same_version_unreferenced(library,monkeypatch):
    conn, engine, drive, _, client = library
    with conn:
        conn.execute("UPDATE cloud_file SET ownership='user' WHERE id='1'")
    run=client.post("/upgrade-runs",json=cmd(policy=POLICY)).json()["id"]
    item=client.get("/upgrade-runs/"+run).json()["items"][0]
    choice=dict(id=item["id"],fileId="2",versionId="v",confirmOwned=True)
    assert client.post("/upgrade-runs/"+run+"/confirm",json=cmd(1,items=[choice])).status_code==202
    asyncio.run(replacement.step(engine))
    before=list(drive.calls)
    entry=client.get("/storage/resources?view=recycle").json()["items"][0]
    assert entry["state"]=="review" and not entry["canRestore"] and entry["canKeep"]
    path="/recycle-entries/"+entry["id"]+"/confirm"
    command=cmd(entry["version"])
    assert client.post(path,json=command).status_code==409  # flag off
    monkeypatch.setenv("AUTOMEDIA_ENABLE_RECYCLE","1")
    with conn:
        conn.execute("INSERT INTO cloud_file_reference VALUES('1','task','synthetic-other',1)")
    assert client.post(path,json=command).status_code==409
    assert conn.execute("SELECT state FROM recycle_entry").fetchone()[0]=="review"
    with conn:
        conn.execute("UPDATE cloud_file_reference SET active=0 WHERE owner='synthetic-other'")
    assert client.post(path,json=cmd(entry["version"]+1)).status_code==409
    accepted=client.post(path,json=command)
    assert accepted.status_code==202, accepted.text
    assert client.post(path,json=command).json()==accepted.json()
    assert conn.execute("SELECT state FROM recycle_entry").fetchone()[0]=="authorized"
    assert drive.calls==before  # not a provider call; no recycle worker run


@pytest.mark.parametrize("from_submission", [False, True])
def test_upgrade_provider_wait_is_durable_after_submission_or_confirmation(acquisition_scope, from_submission):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock
    from app.application import upgrade_acquisition as upgrade
    (conn, engine_or_root, _, path, client), scope = acquisition_scope
    selected = upgrade.ShareFile("123", "测试电影.2020.2160p.mkv", 200)
    due = (datetime.now(timezone.utc) + timedelta(hours=20)).isoformat()
    evidence = dict(type="share", target_cid="42", provider_receive_id="receipt")
    if from_submission:
        evidence["provider_next_check_at"] = due
    provider = SimpleNamespace(
        walk_share=AsyncMock(return_value={"files": [{"fileId": selected.fid, "name": selected.name,
                                                       "size": selected.size, "parents": []}], "truncated": None}),
        ensure_dir_id=AsyncMock(return_value="42"),
        list_bound_directory=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value=evidence),
        share_receive_status=AsyncMock(return_value={"state":"pending","providerNextCheckAt":due}),
    )
    key = upgrade.authorize(conn, *scope, selected, upgrade.preview(conn, *scope, selected), "/temp")
    assert asyncio.run(upgrade.advance(conn, key, provider)) == "observe_only"
    if not from_submission:
        assert asyncio.run(upgrade.advance(conn, key, provider)) == "observe_only"
    transfer = conn.execute("SELECT * FROM transfer_job WHERE id=?", (key,)).fetchone()
    assert transfer["provider_next_check_at"] == due
    assert conn.execute("SELECT next_check_at FROM upgrade_acquisition WHERE id=?", (key,)).fetchone()[0] == due
    calls = provider.share_receive_status.await_count
    listings = provider.list_bound_directory.await_count
    assert asyncio.run(upgrade.advance(conn, key, provider)) == "observe_only"
    assert provider.offload.await_count == 1
    assert provider.share_receive_status.await_count == calls
    assert provider.list_bound_directory.await_count == listings
    assert conn.execute("SELECT submit_result_json FROM transfer_job WHERE id=?", (key,)).fetchone()[0] == transfer["submit_result_json"]
    assert conn.execute("SELECT count(*) FROM cloud_file WHERE transfer_id=?", (key,)).fetchone()[0] == 0

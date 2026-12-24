"""Real signed API -> SQLite owner -> fake 115 -> exact candidate, never a live account."""

import asyncio
from datetime import timedelta
import json
import sqlite3
from uuid import uuid4

import pytest

from app.application import manual_wash_acquisition as intake, manual_wash_batches as batch
from app.application import upgrade_acquisition as legacy
from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
from app.resource_catalog import ResourceCatalog
from app.services.pan115 import CloudFile
from app.services.wash_request_fence import check_wash_request
from test_manual_wash_workspace import MOVIE, publish, receipt
from test_v6_upgrades import acquisition_scope as _acquisition_scope, library as _library
from test_v6_verified_media_specs import media, hdr

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)
acquisition_fixture = pytest.fixture(name="acquisition_scope")(_acquisition_scope.__wrapped__)


class Provider:
    def __init__(self):
        self.sent = self.reads = 0
        self.lost = self.show = self.changed = False
        self.file = {
            "fileId": "123",
            "name": "测试电影.2020.2160p.HEVC.HDR10.mkv",
            "size": 500,
            "parents": [],
        }

    async def walk_share(self, url, **kwargs):
        self.reads += 1
        return {
            "files": [{**self.file, "size": 100 if self.changed else self.file["size"]}],
            "truncated": None,
        }

    async def ensure_dir_id(self, path):
        return "42"

    async def list_bound_directory(self, path, cid, *, max_items):
        return (
            [
                CloudFile(
                    "456",
                    self.file["name"],
                    path + "/" + self.file["name"],
                    500,
                    False,
                    pickcode="demo",
                    parent_id=cid,
                )
            ]
            if self.show
            else []
        )

    async def offload(self, url, path, target_cid, file_ids):
        assert file_ids == ["123"]
        s, c = legacy.Pan115Client._share_credentials(url)
        check_wash_request(
            "d",
            "POST",
            "https://webapi.115.com/share/receive",
            {
                "data": {
                    "share_code": s,
                    "receive_code": c,
                    "cid": target_cid,
                    "file_id": ",".join(file_ids),
                }
            },
        )
        self.sent += 1
        if self.lost:
            raise TimeoutError()
        return {
            "type": "share",
            "target_cid": target_cid,
            "provider_receive_id": "r-123",
            "accepted": True,
        }

    async def share_receive_status(self, code, cid, **kwargs):
        assert kwargs["exact_request"]
        if self.lost:
            return {"state": "not_found", "found": False}
        return {
            "state": "completed" if self.show else "pending",
            "found": True,
            "providerReceiveId": "r-123",
        }


@pytest.fixture
def scene(acquisition_scope, monkeypatch):
    (conn, engine, _, path, client), (root, run, item, _) = acquisition_scope
    # Standalone W3B runs before merge with W3A. Use exact v138 extension columns;
    # on integrated checkout real migration supplies them instead.
    if "lease_until" not in [r[1] for r in conn.execute("PRAGMA table_info(wash_member)")]:
        conn.execute("ALTER TABLE wash_member ADD COLUMN lease_until TEXT")
        conn.execute("ALTER TABLE wash_member ADD COLUMN execution_json TEXT NOT NULL DEFAULT '{}'")
        conn.commit()
    publish(conn, root)
    receipt(conn, root)
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media(1280, 720))
    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "telegram", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/wash-wire-demo"
    )
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    engine.manual_wash_worker_ready = True
    monkeypatch.setenv(batch.ENV_SWITCH, "1")
    monkeypatch.setattr(batch, "preview_key", lambda: b"synthetic-test-only")
    provider = Provider()
    engine.drive = lambda _: ({}, provider)
    monkeypatch.setattr(intake, "provider_for", lambda core, key: core.drive(key)[1])
    asyncio.run(legacy.prepare(conn, root, run, item, resource, "d", provider))
    return conn, engine, provider, client, path, (root, run, item, resource)


def authorize(scene):
    conn, engine, p, client, path, _ = scene
    q = {**MOVIE, "goal": "4k_hdr10_hevc"}
    original = client.post("/wash/workspace", json=q)
    assert original.status_code == 200, original.text
    assert original.json()["plan"]["additionalBytes"] == 500, original.text
    preview = client.post(
        "/wash/preview",
        json={
            "workspace": q,
            "expectedPlanHash": original.json()["planHash"],
            "maxAdditionalBytes": 500,
            "deadlineHours": 6,
        },
    )
    assert preview.json()["canConfirm"], preview.text
    body = {
        "operationId": str(uuid4()),
        "previewId": preview.json()["previewId"],
        "intentHash": preview.json()["intentHash"],
        "confirm": True,
    }
    approved = client.post("/wash/batches", json=body)
    assert approved.status_code == 202, approved.text
    assert client.post("/wash/batches", json=body).json()["id"] == approved.json()["id"]
    group = conn.execute("SELECT * FROM wash_group").fetchone()
    member = conn.execute("SELECT * FROM wash_member").fetchone()
    return group, member


def tick(scene):
    conn, engine, *_ = scene
    with conn:
        conn.execute("UPDATE wash_group SET next_at=NULL")
    assert asyncio.run(intake.step(engine))


@pytest.mark.parametrize(
    "quality,expected", [(None, "waiting"), ("match", "queued"), ("mismatch", "review")]
)
def test_actual_submit_observe_inspect_no_replacement(scene, quality, expected):
    conn, engine, p, client, path, _ = scene
    before = path.read_bytes()
    g, m = authorize(scene)
    assert not asyncio.run(legacy.step(engine))
    with pytest.raises(ValueError, match="原换版批次"):
        asyncio.run(legacy.advance(conn, g["transfer_id"], p))
    tick(scene)
    assert p.sent == 1
    p.show = True
    tick(scene)
    fid = conn.execute(
        "SELECT id FROM cloud_file WHERE transfer_id=?", (g["transfer_id"],)
    ).fetchone()[0]
    if quality:
        mastering = dict(
            side_data_type="Mastering display metadata",
            red_x="32/50",
            red_y="16/50",
            green_x="15/50",
            green_y="30/50",
            blue_x="75/500",
            blue_y="6/100",
            white_point_x="3127/10000",
            white_point_y="3290/10000",
            min_luminance="1/10000",
            max_luminance="1000/1",
        )
        tracks = hdr(side_data_list=[mastering]) if quality == "match" else media(3840, 2160, 10)
        record_inspected_tracks(conn, fid, current_fingerprint(conn, fid), tracks)
        tick(scene)
    row = conn.execute(
        "SELECT state,reason,execution_json FROM wash_member WHERE id=?", (m["id"],)
    ).fetchone()
    assert row["state"] == expected, dict(row)
    if quality:
        rec = conn.execute(
            "SELECT * FROM wash_acquisition_evidence WHERE member_id=?", (m["id"],)
        ).fetchone()
        assert rec["cloud_file_id"] == fid
        assert json.loads(rec["source_json"]) == json.loads(row["execution_json"])["source"]
        if quality == "match":
            from app.repositories import write_transaction

            with write_transaction(conn):
                verified = intake.prepare_acquired_member(
                    conn, *intake.context(engine), m["id"], worker_ready=True
                )
                assert verified["candidate"]["id"] == fid
        else:
            assert not conn.execute("SELECT * FROM organize_plan").fetchone()
    assert path.read_bytes() == before and p.sent == 1 and m["receipt_id"] is None


def test_unknown_restart_never_resubmits_even_with_matching_directory(scene):
    conn, engine, p, client, path, _ = scene
    g, m = authorize(scene)
    p.lost = True
    tick(scene)
    assert p.sent == 1
    p.show = True
    fresh = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()[2])
    fresh.row_factory = sqlite3.Row
    fresh.execute("PRAGMA foreign_keys=ON")
    engine.conn = fresh
    try:
        for _ in range(2):
            with fresh:
                fresh.execute("UPDATE wash_group SET next_at=NULL")
            assert asyncio.run(intake.step(engine))
    finally:
        engine.conn = conn
        fresh.close()
    assert (
        p.sent == 1 and conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "submitting"
    )
    assert not conn.execute(
        "SELECT 1 FROM cloud_file WHERE transfer_id=?", (g["transfer_id"],)
    ).fetchone()


def test_changed_live_manifest_or_revoked_deadline_releases_only_unissued(scene):
    conn, engine, p, _, _, _ = scene
    g, m = authorize(scene)
    p.changed = True
    tick(scene)
    assert p.sent == 0 and conn.execute("SELECT state FROM wash_member").fetchone()[0] == "failed"
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "cancelled"


def test_cancel_before_running_deactivates_legacy_permit(scene):
    conn, engine, p, client, _, _ = scene
    g, m = authorize(scene)
    out = client.post(
        "/wash/batches/" + g["batch_id"] + "/cancel",
        json={"operationId": str(uuid4()), "confirm": True},
    )
    assert out.status_code == 200, out.text
    assert not asyncio.run(legacy.step(engine)) and not asyncio.run(intake.step(engine))
    assert (
        p.sent == 0
        and conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "cancelled"
    )


def test_original_provider_deadline_held(scene):
    conn, engine, p, client, path, _ = scene
    g, m = authorize(scene)
    due = (batch.now_utc() + timedelta(hours=24)).isoformat()
    with conn:
        conn.execute("UPDATE transfer_job SET provider_next_check_at=?", (due,))
    assert not asyncio.run(intake.step(engine)) and p.sent == 0


def test_cold_catalog_read_only_then_one_explicit_share_only(scene):
    conn, engine, p, client, path, _ = scene
    with conn:
        conn.execute("DELETE FROM upgrade_acquisition_preview")
    q = {**MOVIE, "goal": "4k_hdr10_hevc"}
    before = tuple(conn.iterdump())
    reads = p.reads
    got = client.post("/wash/catalog-sources", json=q)
    assert got.status_code == 200, got.text
    assert got.json()["items"], got.text
    assert not client.post("/wash/workspace", json=q).json()["plan"]["episodeKeys"]
    assert p.reads == reads and before == tuple(conn.iterdump())
    body = {
        "workspace": q,
        "sourceId": got.json()["items"][0]["id"],
        "operationId": str(uuid4()),
        "confirm": True,
    }
    result = client.post("/wash/source-manifest", json=body)
    assert result.status_code == 200, result.text
    assert result.json()["verifiedEpisodes"] == 1
    assert client.post("/wash/source-manifest", json=body).json() == result.json()
    assert (
        client.post("/wash/source-manifest", json={**body, "operationId": str(uuid4())}).status_code
        == 409
    )
    assert client.post("/wash/workspace", json=q).json()["plan"]["episodeKeys"] == ["movie"]
    assert (
        p.reads == reads + 1
        and not p.sent
        and not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    )


def test_one_season_two_exact_members_one_submit_third_not_copied(library, monkeypatch):
    from test_manual_wash_batches import seed_two_real_episodes, consent
    from app.services.episode_identity.source_store import EpisodeSourceStore
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.store import EpisodeIdentityStore

    conn, engine, _, path, client = library
    ids, originals = seed_two_real_episodes(library, monkeypatch, phases=("old",))
    if "lease_until" not in [r[1] for r in conn.execute("PRAGMA table_info(wash_member)")]:
        conn.execute("ALTER TABLE wash_member ADD COLUMN lease_until TEXT")
        conn.execute("ALTER TABLE wash_member ADD COLUMN execution_json TEXT")
        conn.commit()
    catalog = ResourceCatalog(conn)
    resource, origin = catalog.ingest(
        "rss", "沧元图 S01E01-E03 1080p SDR HEVC", "https://115.com/s/wash-three"
    )
    catalog.bind_resource_to_media(
        resource,
        tmdb_id=229192,
        media_kind="tv",
        title="沧元图",
        season=1,
        episodes=[1, 2, 3],
        coverage_kind="episode",
    )
    from app.repositories import write_transaction

    with write_transaction(conn):
        ss = EpisodeSourceStore(conn)
        (statement,) = ss.prepare(
            origin, conn.execute("SELECT id FROM episode_series").fetchone()[0]
        )
        EpisodeIdentityStore(conn).record_resolution(
            EpisodeResolver(conn).resolve(ss.claim(statement)), confirmed_by="resolver"
        )
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    names = [f"沧元图.S01E{n:02}.1080p.SDR.HEVC.mkv" for n in (1, 2, 3)]
    submitted = []

    class Pack(Provider):
        async def walk_share(self, url, **kwargs):
            self.reads += 1
            return {
                "files": [
                    dict(fileId=str(120 + n), name=name, parents=[], size=100 + n)
                    for n, name in enumerate(names, 1)
                ]
            }

        async def offload(self, url, path, target_cid, file_ids):
            assert file_ids == ["121", "122"]
            submitted.append(file_ids)
            return {
                "type": "share",
                "target_cid": target_cid,
                "provider_receive_id": "r-123",
                "accepted": True,
            }

        async def list_bound_directory(self, path, cid, *, max_items):
            if not self.show:
                return []
            assert max_items == 3
            return [
                CloudFile(
                    str(220 + n),
                    name,
                    path + "/" + name,
                    100 + n,
                    False,
                    pickcode=str(320 + n),
                    parent_id=cid,
                )
                for n, name in enumerate(names[:2], 1)
            ]

    p = Pack()
    engine.drive = lambda _: ({}, p)
    monkeypatch.setattr(intake, "provider_for", lambda core, key: core.drive(key)[1])
    req = dict(kind="tv", tmdbId=229192, season=1, scope="season", goal="1080p_sdr_hevc")
    discovery = client.post("/wash/catalog-sources", json=req).json()
    (found,) = discovery["items"]
    assert found["possibleEpisodes"] == 2
    check = client.post(
        "/wash/source-manifest",
        json={
            "workspace": req,
            "sourceId": found["id"],
            "operationId": str(uuid4()),
            "confirm": True,
        },
    )
    assert check.status_code == 200, check.text
    assert check.json()["verifiedEpisodes"] == 2
    w = client.post("/wash/workspace", json=req).json()
    plan = w["plan"]
    assert plan["episodeKeys"] == ["S01E01", "S01E02"] and plan["additionalBytes"] == 203
    preview = client.post(
        "/wash/preview",
        json={"workspace": req, "maxAdditionalBytes": 203, "expectedPlanHash": w["planHash"]},
    ).json()
    assert preview["canConfirm"], preview
    posted = client.post("/wash/batches", json=consent(preview))
    assert posted.status_code == 202, posted.text
    assert asyncio.run(intake.step(engine)) and submitted == [["121", "122"]]
    p.show = True
    with conn:
        conn.execute("UPDATE wash_group SET next_at=NULL")
    assert asyncio.run(intake.step(engine))
    assert p.reads == 2 and submitted == [["121", "122"]]
    assert (
        conn.execute(
            "SELECT count(*) FROM wash_member WHERE reason='acquired_specs_unverified'"
        ).fetchone()[0]
        == 2
    )
    assert all(k.read_bytes() == v for k, v in originals.items())


def test_global_risk_preserves_authorized_group_and_can_cancel(scene):
    conn, engine, p, client, _, _ = scene
    g, m = authorize(scene)
    due = (batch.now_utc() + timedelta(hours=24)).isoformat()
    with conn:
        conn.execute("INSERT INTO cloud_drive_instance VALUES('other','模拟','pan115',0,'now')")
        conn.execute(
            """INSERT INTO pan115_runtime_state(drive_id,circuit_state,circuit_until,risk_count,updated_at)
                     VALUES('other','open',?,1,'now')""",
            (due,),
        )
    assert not asyncio.run(intake.step(engine)) and not p.sent
    assert conn.execute("SELECT next_at FROM wash_group").fetchone()[0] == due
    assert conn.execute("SELECT state FROM wash_member").fetchone()[0] == "queued"


def test_concurrent_account_change_at_socket_stops_once_consumed(scene):
    conn, engine, p, client, path, _ = scene
    before = path.read_bytes()
    g, m = authorize(scene)
    original = p.offload

    async def changed_account(*args, **kwargs):
        with conn:
            conn.execute(
                "INSERT INTO cloud_drive_config(drive_id,key,value) VALUES('d','auth-revision','changed-test')"
            )
        return await original(*args, **kwargs)

    p.offload = changed_account
    tick(scene)
    assert p.sent == 0 and path.read_bytes() == before
    assert conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "observe_only"
    tick(scene)
    assert p.sent == 0 and not conn.execute("SELECT 1 FROM wash_acquisition_evidence").fetchone()


def test_changed_manifest_cannot_broaden_selection_and_legacy_cannot_spend(scene):
    conn, engine, p, _, path, scope = scene
    g, m = authorize(scene)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="原换版批次"):
        legacy.consume(conn, g["transfer_id"], legacy.ShareFile("123", p.file["name"], 500))
    with conn:
        conn.execute("""UPDATE transfer_job SET selected_file_ids_json='["123","999"]'""")
    tick(scene)
    assert p.sent == 0 and path.read_bytes() == before


def test_native_wire_scope_no_global_listing_or_duplicate_fallback(scene, monkeypatch):
    from app.services.wash_request_fence import bound_directory, scope as exact_scope
    from app.services.pan115 import Pan115Client
    from test_pan115_clients import reply

    conn, engine, p, _, _, _ = scene
    g, _ = authorize(scene)
    claimed = intake._claim(engine)
    assert claimed
    _, owner = claimed
    with pytest.raises(ValueError), bound_directory("/", "0"):
        owner.http("d", "GET", "/files", {"params": {"cid": "0", "offset": "0", "limit": "1"}})
    with pytest.raises(ValueError):
        owner.http("d", "GET", "/files/getid", {"params": {"path": "/different-work"}})
    with pytest.raises(ValueError):
        owner.http(
            "d",
            "GET",
            "/share/snap",
            {"params": {"share_code": "other", "receive_code": "", "limit": "100"}},
        )
    with pytest.raises(ValueError):
        owner.http("d", "GET", "/unrelated", {})
    client = Pan115Client("d", "115", {"cookie": "UID=synthetic"})
    calls = []

    async def fake(_method, _url, **kwargs):
        calls.append(kwargs["data"])
        return reply({"state": False, "errno": 4100024})

    monkeypatch.setattr(client, "_request", fake)
    with exact_scope(lambda *args: None):
        res = asyncio.run(client.share_receive("synthetic", "", "33", ["111", "222"]))
    assert res["duplicate"] and len(calls) == 1
    assert calls[0]["file_id"] == "111,222" and "is_check" not in calls[0]


@pytest.mark.parametrize(
    "raw,id_ok",
    [
        (
            {
                "state": True,
                "count": 1,
                "data": [{"fid": "7", "cid": "0", "n": "single.mkv", "s": "22"}],
            },
            True,
        ),
        ({"state": True, "data": [{"fid": "7", "n": "single.mkv", "s": "22"}]}, False),
        (
            {
                "state": True,
                "count": 1,
                "data": [{"fid": "7", "file_id": "9", "n": "single.mkv", "s": "22"}],
            },
            False,
        ),
        (
            {
                "state": True,
                "count": 1,
                "data": [{"fid": "7", "cid": "999", "n": "single.mkv", "s": "22"}],
            },
            False,
        ),
    ],
)
def test_native_bounded_manifest_proves_complete_and_file_parent(monkeypatch, raw, id_ok):
    from app.services.wash_request_fence import scope as exact_scope
    from app.services.pan115 import Pan115Client, Pan115ShareUncertainError
    from test_pan115_clients import reply

    client = Pan115Client("d", "115", {"cookie": "UID=synthetic"})

    async def fake(_method, _url, **kwargs):
        assert kwargs["bypass_cache"]
        return reply(raw)

    monkeypatch.setattr(client, "_request", fake)
    with exact_scope(lambda *args: None):
        try:
            m = asyncio.run(
                client.walk_share("https://115.com/s/synthetic", max_directories=1, max_seconds=2)
            )
        except Pan115ShareUncertainError:
            assert not id_ok
        else:
            assert (m["truncated"] is None and len(m["files"]) == 1) == id_ok, m


def test_two_exact_preview_runs_are_not_conflicting_sources(scene):
    conn, engine, p, client, _, _ = scene
    q = {**MOVIE, "goal": "4k_hdr10_hevc"}
    choices = client.post("/wash/catalog-sources", json=q).json()["items"]
    assert len(choices) == 1
    response = client.post(
        "/wash/source-manifest",
        json={
            "workspace": q,
            "sourceId": choices[0]["id"],
            "confirm": True,
            "operationId": str(uuid4()),
        },
    )
    assert response.status_code == 200, response.text
    assert conn.execute("SELECT COUNT(*) FROM upgrade_acquisition_preview").fetchone()[0] == 2
    group, _ = authorize(scene)
    assert group["transfer_id"] and p.sent == 0


def test_native_adapter_scripted_wire_never_reads_root_or_acquires_share_folder(scene, monkeypatch):
    """Use actual manifest, directory, native FID form, and receipt parsers; fake HTTP only."""
    from pathlib import PurePosixPath
    from app.services.pan115 import Pan115Client
    from app.application import acquisition
    from test_pan115_clients import reply

    conn, engine, p, _, path, _ = scene
    snapshot = path.read_bytes()
    group, member = authorize(scene)
    client = Pan115Client("d", "fixture", {"cookie": "UID=not-a-real-cookie"}, conn=conn)
    engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, client)
    tx = conn.execute("SELECT * FROM transfer_job WHERE id=?", (group["transfer_id"],)).fetchone()
    dest = acquisition.batch_path(tx["target_dir"], tx["id"])
    working = PurePosixPath(dest)
    known = {
        str(parent): str(500 + i) for i, parent in enumerate(working.parents) if str(parent) != "/"
    }
    target_parent = known[str(working.parent)]
    share, access = client._share_credentials(tx["url"])
    requests = []
    added = False
    sent = False

    async def wire(method, url, **kwargs):
        nonlocal sent, added
        check_wash_request("d", method, url, kwargs)
        q = kwargs.get("params") or {}
        d = kwargs.get("data") or {}
        requests.append((method, url, d))
        if url.endswith("/share/snap"):
            return reply(
                {
                    "state": True,
                    "count": 1,
                    "data": [{"fid": "123", "cid": "0", "n": p.file["name"], "s": "500"}],
                }
            )
        if url.endswith("/files/getid"):
            ident = known.get(q["path"], "0")
            return reply({"state": True, "id": ident})
        if url.endswith("/files/add"):
            assert d == {"pid": target_parent, "cname": working.name} and not added
            added = True
            known[dest] = "777"
            return reply({"state": True, "cid": "777"})
        if url.endswith("/files"):
            assert q["cid"] != "0" and q["offset"] == "0" and int(q["limit"]) <= 50
            rows = []
            if q["cid"] == target_parent and added:
                rows = [{"cid": "777", "pid": target_parent, "n": working.name}]
            if q["cid"] == "777" and sent:
                rows = [
                    {
                        "fid": "888",
                        "cid": "777",
                        "n": p.file["name"],
                        "s": "500",
                        "pc": "syntheticpick",
                    }
                ]
            return reply({"state": True, "count": len(rows), "data": rows, "cid": q["cid"]})
        if url.endswith("/share/receive"):
            assert not sent and d == {
                "cid": "777",
                "share_code": share,
                "receive_code": access,
                "file_id": "123",
            }
            sent = True
            return reply(
                {"state": True, "data": {"receive_id": "receipt-r123", "target_cid": "777"}}
            )
        if url.endswith("/history/receive_list"):
            assert q == {"offset": "0", "limit": "100"}
            return reply(
                {
                    "state": True,
                    "data": [
                        {
                            "receive_id": "receipt-r123",
                            "share_code": share,
                            "to_cid": "777",
                            "status": "completed",
                        }
                    ],
                }
            )
        raise AssertionError(url)

    monkeypatch.setattr(client, "_request", wire)
    tick(scene)
    assert sent, (requests, dict(conn.execute("SELECT * FROM wash_member").fetchone()))
    tick(scene)
    assert conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "candidate"
    assert (
        conn.execute("SELECT reason FROM wash_member").fetchone()[0] == "acquired_specs_unverified"
    )
    assert path.read_bytes() == snapshot


def test_lost_response_verified_recovery_keeps_same_remote_receipt_across_rechecks(scene):
    conn, engine, p, _, path, _ = scene
    g, _ = authorize(scene)
    snap = path.read_bytes()
    p.lost = True
    tick(scene)
    p.show = True
    r = ["first-original"]

    async def history(*args, **kwargs):
        return {"state": "completed", "found": True, "providerReceiveId": r[0]}

    p.share_receive_status = history
    tick(scene)
    assert (
        conn.execute("SELECT observed_receipt_id FROM wash_group").fetchone()[0] == "first-original"
    )
    with conn:
        conn.execute(
            "UPDATE transfer_job SET last_checked_at=datetime('now','-1 minute')||'+00:00'"
        )
    r[0] = "another-receipt"
    tick(scene)
    assert not conn.execute(
        "SELECT 1 FROM cloud_file WHERE transfer_id=?", (g["transfer_id"],)
    ).fetchone()
    r[0] = "first-original"
    tick(scene)
    assert tuple(conn.execute("SELECT state,provider_receive_id FROM transfer_job").fetchone()) == (
        "completed",
        "first-original",
    )
    assert p.sent == 1 and path.read_bytes() == snap


def test_receipt_checks_back_off_and_stop_without_releasing_original_authority(scene):
    conn, engine, p, _, path, _ = scene
    g, _ = authorize(scene)
    p.lost = True
    original = path.read_bytes()
    tick(scene)
    for expected in intake.OBSERVE_BACKOFF_MINUTES:
        start = batch.now_utc()
        tick(scene)
        due = conn.execute("SELECT next_at FROM wash_group").fetchone()[0]
        assert batch._timestamp(due) >= start + timedelta(minutes=expected - 0.01)
        assert not asyncio.run(intake.step(engine))
    tick(scene)
    assert not asyncio.run(intake.step(engine))
    assert (
        conn.execute("SELECT reason FROM wash_member").fetchone()[0]
        == "original_receipt_unconfirmed"
    )
    assert tuple(
        conn.execute("SELECT state,submitted_at IS NOT NULL FROM transfer_job").fetchone()
    ) == ("submitting", 1)
    assert conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "observe_only"
    assert p.sent == 1 and path.read_bytes() == original


def test_expired_observation_with_future_provider_deadline_stops_locally(scene, monkeypatch):
    conn, engine, p, *_ = scene
    authorize(scene)
    p.lost = True
    tick(scene)

    async def never(*args, **kwargs):
        pytest.fail("must not contact original receipt endpoint")

    p.share_receive_status = never
    future = batch.now_utc() + timedelta(days=2)
    monkeypatch.setattr(batch, "now_utc", lambda: future)
    with conn:
        conn.execute("UPDATE transfer_job SET provider_next_check_at='2099-01-01T00:00:00+00:00'")
    assert asyncio.run(intake.step(engine))
    assert not asyncio.run(intake.step(engine))
    assert (
        p.sent == 1
        and conn.execute("SELECT reason FROM wash_member").fetchone()[0]
        == "original_receipt_unconfirmed"
    )
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    from nas_release import ReleaseBusy, require_idle

    with pytest.raises(ReleaseBusy):
        require_idle(conn)
    req = {**MOVIE, "goal": "4k_hdr10_hevc"}
    browser = scene[3]
    current = browser.post("/wash/workspace", json=req).json()
    assert current["plan"]["retainedMembers"] == [
        {"episodeKey": "movie", "reason": "original_receipt_unconfirmed"}
    ]
    assert not current["sources"]
    assert not browser.post("/wash/catalog-sources", json=req).json()["items"]


def test_expired_unissued_group_with_global_cooldown_releases_only_its_permit(scene, monkeypatch):
    conn, engine, p, *_ = scene
    authorize(scene)
    with conn:
        conn.execute("UPDATE wash_group SET next_at='2099-01-01T00:00:00+00:00'")
    future = batch.now_utc() + timedelta(days=2)
    monkeypatch.setattr(batch, "now_utc", lambda: future)
    assert asyncio.run(intake.step(engine))
    assert not asyncio.run(intake.step(engine))
    assert not p.sent
    assert conn.execute("SELECT reason FROM wash_member").fetchone()[0] == "authorization_expired"
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "cancelled"


def test_claimed_observation_expires_at_native_account_socket(scene, monkeypatch):
    from test_manual_wash_native_pipeline import native
    from app.services import wash_request_fence as fence

    conn, engine, fake, _, path, _ = scene
    g, _ = authorize(scene)
    tick(scene)
    assert (
        fake.sent == 1
        and conn.execute("SELECT state FROM upgrade_acquisition").fetchone()[0] == "observe_only"
    )
    baseline = path.read_bytes()
    cutoff = batch._timestamp(conn.execute("SELECT deadline_at FROM wash_batch").fetchone()[0])
    clock = [cutoff - timedelta(seconds=1)]
    monkeypatch.setattr(batch, "now_utc", lambda: clock[0])
    seen = {"fence": 0, "permitted": 0, "transport": 0}
    capture = fence.capture_wash_request

    def capture_with_clock(*args):
        guard = capture(*args)
        assert guard is not None

        def check():
            seen["fence"] += 1
            clock[0] = cutoff + timedelta(seconds=1)
            guard()
            seen["permitted"] += 1
            raise AssertionError("expired permission reached transport boundary")

        return check

    monkeypatch.setattr(fence, "capture_wash_request", capture_with_clock)

    def wire(_):
        seen["transport"] += 1
        raise AssertionError("no expired network request")

    async def exercise():
        client, coord = native(conn, monkeypatch, wire)
        engine.drive = lambda _: ({"id": "d", "kind": "pan115"}, client)
        try:
            assert await intake.step(engine)
            assert await intake.step(engine)
            assert not await intake.step(engine)
        finally:
            await coord.close()

    asyncio.run(exercise())
    assert seen == {"fence": 1, "permitted": 0, "transport": 0}
    assert path.read_bytes() == baseline and fake.sent == 1
    assert (
        conn.execute("SELECT reason FROM wash_member").fetchone()[0]
        == "original_receipt_unconfirmed"
    )
    assert tuple(
        conn.execute("SELECT state,submitted_at IS NOT NULL FROM transfer_job").fetchone()
    ) == ("submitting", 1)
    assert (
        conn.execute(
            "SELECT state FROM upgrade_acquisition WHERE id=?", (g["transfer_id"],)
        ).fetchone()[0]
        == "observe_only"
    )


@pytest.mark.parametrize(
    "unavailable", ["execution_disabled", "target_unavailable", "account_blocked", "cooldown"]
)
def test_catalog_check_capability_matches_server_admission(scene, monkeypatch, unavailable):
    conn, engine, p, client, path, _ = scene
    req = {**MOVIE, "goal": "4k_hdr10_hevc"}
    (original,) = client.post("/wash/catalog-sources", json=req).json()["items"]
    assert original["canCheck"] and original["disabledReason"] is None
    baseline = path.read_bytes(), p.reads, p.sent
    if unavailable == "execution_disabled":
        monkeypatch.delenv(batch.ENV_SWITCH)
    elif unavailable == "target_unavailable":
        engine.config.tempDir = None
    elif unavailable == "account_blocked":
        conn.execute(
            """INSERT INTO pan115_runtime_state(drive_id,circuit_state,circuit_until,risk_count,updated_at)
            VALUES('d','open','2099-01-01T00:00:00+00:00',1,'now')"""
        )
        conn.commit()
    else:
        with conn:
            conn.execute(
                "INSERT INTO wash_source_check VALUES(?,?,?,?,?,?,?,NULL)",
                (
                    str(uuid4()),
                    "fixture",
                    engine.config.inventory["rootId"],
                    "d",
                    original["id"],
                    (batch.now_utc() - timedelta(minutes=2)).isoformat(),
                    (batch.now_utc() + timedelta(minutes=8)).isoformat(),
                ),
            )
    (item,) = client.post("/wash/catalog-sources", json=req).json()["items"]
    assert not item["canCheck"] and item["disabledReason"] == unavailable
    op = str(uuid4())
    result = client.post(
        "/wash/source-manifest",
        json={
            "workspace": req,
            "sourceId": original["id"],
            "operationId": op,
            "confirm": True,
        },
    )
    assert result.status_code == 409 and result.json()["detail"] == "本次核实未发起，请重新查看资源"
    assert not conn.execute(
        "SELECT 1 FROM wash_source_check WHERE operation_id=?", (op,)
    ).fetchone()
    assert (path.read_bytes(), p.reads, p.sent) == baseline

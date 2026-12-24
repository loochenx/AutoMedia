"""Combined W3 native account queue and real STRM/SQLite; all HTTP scripted."""

import asyncio
import json
from pathlib import PurePosixPath
from datetime import timedelta
from app.application import manual_wash_batches as batches
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from app.application import (
    acquisition,
    manual_wash_acquisition as intake,
    manual_wash_dispatch as dispatch,
    manual_wash_discovery as discovery,
)
from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
from app.contracts.manual_wash import WashManifestRequest
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.source_store import EpisodeSourceStore
from app.services.episode_identity.store import EpisodeIdentityStore
from app.services.pan115 import Pan115Client
from app.services.pan115_guard import Pan115GuardRegistry, Pan115RequestCoordinator
from app.services.strm import parse_signed_redirect_url
from app.services.wash_request_fence import bound_directory, listed_directory, scope
from test_manual_wash_batches import consent, seed_two_real_episodes
from test_v6_upgrades import library as _library
from test_v6_verified_media_specs import media

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)


def native(conn, monkeypatch, wire):
    """Only MockTransport is installed, including for the existing account worker."""
    coordinator = Pan115RequestCoordinator("d", conn)
    monkeypatch.setattr(Pan115GuardRegistry, "get", lambda *_a, **_kw: coordinator)
    monkeypatch.setattr(coordinator, "READ_INTERVAL", 0)
    monkeypatch.setattr(coordinator, "WRITE_INTERVAL", 0)
    monkeypatch.setattr(
        "app.services.pan115.get_httpx_client",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    provider = Pan115Client("d", "fixture", {"cookie": "UID=synthetic"}, conn=conn)
    return provider, coordinator


@pytest.mark.parametrize("worker_born_scoped", [False, True])
def test_account_worker_carries_request_scope_not_creator_scope(
    library, monkeypatch, worker_born_scoped
):
    conn, *_ = library
    seen, checks = [], []

    def wire(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"state": True})

    def validate(drive, method, path, kwargs):
        checks.append((drive, method, path, listed_directory()))
        if path == "/denied":
            raise ValueError("fixture socket guard")

    async def run():
        provider, coordinator = native(conn, monkeypatch, wire)
        try:
            if not worker_born_scoped:
                await provider._request("GET", "https://webapi.115.com/warm")
            with scope(validate), bound_directory("/exact", "777"):
                await provider._request("GET", "https://webapi.115.com/allowed")
                with pytest.raises(ValueError, match="fixture socket guard"):
                    await provider._request("POST", "https://webapi.115.com/denied", kind="write")
            await provider._request("GET", "https://webapi.115.com/ordinary")
            assert checks == [
                ("d", "GET", "/allowed", ("/exact", "777")),
                ("d", "POST", "/denied", ("/exact", "777")),
            ]
            assert seen == ([] if worker_born_scoped else ["/warm"]) + ["/allowed", "/ordinary"]
        finally:
            await coordinator.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "finish_second,lose_receive", [(False, False), (True, False), (True, True)]
)
def test_native_grouped_pack_acquire_switch_one_unknown_preserve_other_and_receipt(
    library, monkeypatch, finish_second, lose_receive
):
    conn, engine, _, path, browser = library
    _, originals = seed_two_real_episodes(library, monkeypatch, phases=("old",), series_dir=True)
    catalog = ResourceCatalog(conn)
    resource, origin = catalog.ingest(
        "rss", "沧元图 S01E01-E03 1080p SDR HEVC", "https://115.com/s/wash-native-three"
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
    with write_transaction(conn):
        ss = EpisodeSourceStore(conn)
        (statement,) = ss.prepare(
            origin, conn.execute("SELECT id FROM episode_series").fetchone()[0]
        )
        EpisodeIdentityStore(conn).record_resolution(
            EpisodeResolver(conn).resolve(ss.claim(statement)), confirmed_by="resolver"
        )
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    monkeypatch.setattr(dispatch, "INTER_MEMBER_SECONDS", 0)
    req = dict(kind="tv", tmdbId=229192, season=1, scope="season", goal="1080p_sdr_hevc")
    names = [f"沧元图.S01E{n:02}.1080p.SDR.HEVC.mkv" for n in (1, 2, 3)]
    known = {"/library": "42", "/incoming": "50", "/incoming/AutoMedia": "51"}
    physical = {
        r["fid"]: dict(path=r["path"], size=r["size"], pc=r["pickcode"])
        for r in conn.execute(
            "SELECT * FROM cloud_file WHERE state='delivered' AND id LIKE 'old-cloud-%'"
        )
    }
    posts, reads = [], []
    share, access = Pan115Client._share_credentials("https://115.com/s/wash-native-three")

    def response(data):
        return httpx.Response(200, json={"state": True, **data})

    def wire(request):
        url = request.url.path
        q = dict(request.url.params)
        d = {k: v[0] for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()}
        dest_row = conn.execute(
            "SELECT t.* FROM transfer_job t JOIN wash_group g ON g.transfer_id=t.id"
        ).fetchone()
        if dest_row:
            dest = PurePosixPath(acquisition.batch_path(dest_row["target_dir"], dest_row["id"]))
            for i, parent in enumerate(dest.parents):
                if str(parent) != "/":
                    known.setdefault(str(parent), str(500 + i))
        if request.method == "POST":
            posts.append((url, d))
        else:
            reads.append((url, q))
        if url == "/share/snap":
            assert q["share_code"] == share
            return response(
                {
                    "count": 3,
                    "data": [
                        {"fid": str(120 + n), "cid": "0", "n": name, "s": str(100 + n)}
                        for n, name in enumerate(names, 1)
                    ],
                }
            )
        if url == "/files/getid":
            assert q["path"] != "/"
            return response({"id": known.get(q["path"], "0")})
        if url == "/files/add":
            assert d == {"pid": known[str(dest.parent)], "cname": dest.name}
            assert str(dest) not in known
            known[str(dest)] = "777"
            return response({"cid": "777"})
        if url == "/files":
            cid = q["cid"]
            assert cid != "0" and q["offset"] == "0" and int(q["limit"]) <= 201
            folder = next(k for k, v in known.items() if v == cid)
            rows = [
                {"cid": v, "pid": cid, "n": PurePosixPath(k).name}
                for k, v in known.items()
                if str(PurePosixPath(k).parent) == folder
            ]
            rows += [
                {
                    "fid": fid,
                    "cid": cid,
                    "n": PurePosixPath(f["path"]).name,
                    "s": str(f["size"]),
                    "pc": f["pc"],
                }
                for fid, f in physical.items()
                if str(PurePosixPath(f["path"]).parent) == folder
            ]
            return response({"count": len(rows), "cid": cid, "data": rows})
        if url == "/share/receive":
            assert d == {
                "cid": "777",
                "share_code": share,
                "receive_code": access,
                "file_id": "121,122",
            }
            for n, name in enumerate(names[:2], 1):
                physical[str(220 + n)] = dict(
                    path=str(dest / name), size=100 + n, pc=f"pick{220 + n}"
                )
            if lose_receive:
                raise httpx.ReadTimeout("synthetic lost response", request=request)
            return response({"data": {"receive_id": "r-native", "target_cid": "777"}})
        if url == "/history/receive_list":
            return response(
                {
                    "data": [
                        {
                            "receive_id": "r-native",
                            "share_code": share,
                            "target_cid": "777",
                            "status": "completed",
                            "create_time": dest_row["submitted_at"],
                        }
                    ]
                }
            )
        if url in {"/files/edit", "/files/move"}:
            action = "rename" if url == "/files/edit" else "move"
            (record,) = conn.execute(
                "SELECT * FROM cloud_operation WHERE action=? AND state='submitting'", (action,)
            ).fetchall()
            assert json.loads(record["request_json"])["sentAt"]
            fid = d.get("fid") or d["fid[0]"]
            assert fid in {"221", "222"}
            f = physical[fid]
            if action == "rename":
                f["path"] = str(PurePosixPath(f["path"]).with_name(d["file_name"]))
            else:
                f["path"] = str(
                    PurePosixPath(next(k for k, v in known.items() if v == d["pid"]))
                    / PurePosixPath(f["path"]).name
                )
            return response({})
        raise AssertionError((request.method, url, q, d))

    async def run():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
        try:
            # Pre-existing persistent queue, NOT created inside a wash context.
            assert await provider._get_dir_id("/library", fresh=True) == "42"
            found = browser.post("/wash/catalog-sources", json=req).json()["items"]
            (source,) = found
            assert source["possibleEpisodes"] == 2
            checked = await discovery.inspect_one(
                engine,
                WashManifestRequest.model_validate(
                    dict(
                        workspace=req, sourceId=source["id"], operationId=str(uuid4()), confirm=True
                    )
                ),
            )
            assert checked.verifiedEpisodes == 2
            w = browser.post("/wash/workspace", json=req).json()
            assert w["plan"]["episodeKeys"] == ["S01E01", "S01E02"]
            assert w["plan"]["additionalBytes"] == 203
            preview = browser.post(
                "/wash/preview",
                json=dict(workspace=req, maxAdditionalBytes=203, expectedPlanHash=w["planHash"]),
            ).json()
            assert preview["canConfirm"], preview
            command = consent(preview)
            approved = browser.post("/wash/batches", json=command)
            assert approved.status_code == 202, approved.text
            bid = approved.json()["id"]
            assert await intake.step(engine)
            assert [p[0] for p in posts] == ["/files/add", "/share/receive"], posts
            with conn:
                conn.execute("UPDATE wash_group SET next_at=NULL")
            if lose_receive:
                await coordinator.close()
                provider, coordinator = native(conn, monkeypatch, wire)
                engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
                assert await intake.step(engine)
                assert (
                    conn.execute("SELECT observed_receipt_id FROM wash_group").fetchone()[0]
                    == "r-native"
                )
                assert not conn.execute(
                    "SELECT 1 FROM cloud_file WHERE fid IN ('221','222')"
                ).fetchone()
                with conn:
                    conn.execute("UPDATE wash_group SET next_at=NULL")
                    conn.execute(
                        "UPDATE transfer_job SET last_checked_at=? WHERE id IN (SELECT transfer_id FROM wash_group)",
                        ((batches.now_utc() - timedelta(seconds=60)).isoformat(),),
                    )
            assert await intake.step(engine)
            assert (
                conn.execute(
                    "SELECT count(*) FROM wash_member WHERE reason='acquired_specs_unverified'"
                ).fetchone()[0]
                == 2
            )
            # Single independent measurement already in the inspection receipt; no header probe/playback.
            candidate = conn.execute("SELECT id FROM cloud_file WHERE fid='221'").fetchone()[0]
            record_inspected_tracks(
                conn, candidate, current_fingerprint(conn, candidate), media(1920, 1080)
            )
            with conn:
                conn.execute("UPDATE wash_group SET next_at=NULL")
            assert await intake.step(engine)
            reads_before = len(reads)
            assert await dispatch.step(engine)
            assert 0 < len(reads) - reads_before <= dispatch.MAX_MEMBER_GETS
            outcome = browser.get("/wash/batches/" + bid).json()
            assert outcome["counts"]["completed"] == 1, outcome
            assert outcome["counts"]["waiting"] == 1, outcome
            p1, p2 = sorted(originals)
            assert p1.read_bytes() != originals[p1] and p2.read_bytes() == originals[p2]
            assert parse_signed_redirect_url(p1.read_text()) == (
                physical["221"]["path"],
                "pick221",
                "d",
            )
            assert (
                conn.execute("SELECT state FROM cloud_file WHERE id='old-cloud-1'").fetchone()[0]
                == "protected"
            )
            assert (
                conn.execute("SELECT state FROM cloud_file WHERE id='old-cloud-2'").fetchone()[0]
                == "delivered"
            )
            assert "223" not in physical
            with conn:
                conn.execute("UPDATE wash_group SET next_at=NULL")
            assert await intake.step(engine)
            assert (
                conn.execute("SELECT reason FROM wash_member WHERE state='waiting'").fetchone()[0]
                == "inventory_wait"
            )
            assert not await dispatch.step(engine)
            replay = browser.post("/wash/batches", json=command)
            assert replay.json()["id"] == bid
            assert [p[0] for p in posts] == [
                "/files/add",
                "/share/receive",
                "/files/edit",
                "/files/move",
            ]
            assert p2.read_bytes() == originals[p2]
            assert sum(u == "/share/snap" for u, _ in reads) == 2
            if finish_second:
                from app.application.asset_inventory import scan_root
                from app.config import AppPaths
                from app.services.episode_identity.inventory_backfill import backfill_inventory_page

                root = engine.config.inventory["rootId"]
                # Actual local inventory republication, not DB-state injection.
                scanned = scan_root(conn, root, signing_key=AppPaths.STRM_KEY.read_bytes())
                assert scanned["status"] == "published", scanned
                page = backfill_inventory_page(conn, root, scanned["id"], checkpoint=lambda: None)
                assert not page.remaining
                candidate = conn.execute("SELECT id FROM cloud_file WHERE fid='222'").fetchone()[0]
                record_inspected_tracks(
                    conn, candidate, current_fingerprint(conn, candidate), media(1920, 1080)
                )
                with conn:
                    conn.execute("UPDATE wash_group SET next_at=NULL")
                assert await intake.step(engine)
                reads_before = len(reads)
                assert await dispatch.step(engine)
                assert 0 < len(reads) - reads_before <= dispatch.MAX_MEMBER_GETS
                final = browser.get("/wash/batches/" + bid).json()
                assert final["counts"]["completed"] == 2, final
                assert final["state"] == "completed"
                assert parse_signed_redirect_url(p2.read_text()) == (
                    physical["222"]["path"],
                    "pick222",
                    "d",
                )
                assert (
                    conn.execute(
                        "SELECT count(*) FROM cloud_file WHERE id LIKE 'old-cloud-%' AND state='protected'"
                    ).fetchone()[0]
                    == 2
                )
                assert [p[0] for p in posts] == [
                    "/files/add",
                    "/share/receive",
                    "/files/edit",
                    "/files/move",
                    "/files/edit",
                    "/files/move",
                ]
                assert not await intake.step(engine) and not await dispatch.step(engine)
                assert sum(u == "/share/snap" for u, _ in reads) == 2
        finally:
            await coordinator.close()

    asyncio.run(run())


def test_member_physical_read_budget_and_deadline_inside_existing_worker(library, monkeypatch):
    from app.services.wash_request_fence import read_budget, WashReadBudgetExceeded

    conn, *_ = library
    seen = []

    def wire(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"state": True})

    async def run():
        provider, guard = native(conn, monkeypatch, wire)
        expired = False

        def before():
            if expired:
                raise dispatch.AuthorityExpired("fixture deadline")

        try:
            await provider._request("GET", "https://webapi.115.com/warm")
            with read_budget(1, before):
                await provider._request("GET", "https://webapi.115.com/one")
                with pytest.raises(WashReadBudgetExceeded):
                    await provider._request("GET", "https://webapi.115.com/over")
            with read_budget(1, before):
                expired = True
                with pytest.raises(dispatch.AuthorityExpired):
                    await provider._request("GET", "https://webapi.115.com/expired")
            await provider._request("GET", "https://webapi.115.com/ordinary")
            assert seen == ["/warm", "/one", "/ordinary"]
        finally:
            await guard.close()

    asyncio.run(run())

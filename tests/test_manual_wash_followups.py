"""Real local exception consent and latest-receipt undo through the existing dispatcher."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from app.application import (
    manual_wash_dispatch as dispatch,
    replacement,
)
from app.application import manual_wash_acquisition as intake
from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
from app.services.strm import parse_signed_redirect_url
from test_manual_wash_acquisition import scene as _scene, authorize, tick
from test_manual_wash_batches import runtime as _runtime, consent
from test_manual_wash_execution import setup, ExistingDrive, advance_clock
from test_v6_upgrades import library as _library, acquisition_scope as _acquisition_scope
from test_v6_verified_media_specs import media

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)
acquisition_fixture = pytest.fixture(name="acquisition_scope")(_acquisition_scope.__wrapped__)
runtime_fixture = pytest.fixture(name="runtime")(_runtime.__wrapped__)
scene_fixture = pytest.fixture(name="scene")(_scene.__wrapped__)


def alternate(scene, monkeypatch):
    conn, engine, p, client, path, _ = scene
    g, m = authorize(scene)
    tick(scene)
    p.show = True
    tick(scene)
    candidate = conn.execute(
        "SELECT id FROM cloud_file WHERE transfer_id=?", (g["transfer_id"],)
    ).fetchone()[0]
    record_inspected_tracks(
        conn, candidate, current_fingerprint(conn, candidate), media(3840, 2160, 10)
    )
    tick(scene)
    # Existing exact obtained file adapter, no second retrieval permitted.
    fake = ExistingDrive(conn)
    fake.files = {
        r["fid"]: dict(r)
        for r in conn.execute("SELECT * FROM cloud_file WHERE id IN ('1',?)", (candidate,))
    }
    monkeypatch.setattr(intake, "provider_for", lambda *_: fake)
    engine.drive = lambda _: ({"id": "d"}, fake)
    url = f"/wash/batches/{g['batch_id']}/decisions/{m['id']}"
    return conn, engine, p, client, path, g, m, candidate, fake, url


@pytest.mark.parametrize("choice", ["accept", "keep"])
def test_exact_alternate_is_one_canonical_decision_and_real_outcome(scene, monkeypatch, choice):
    conn, engine, p, client, path, g, m, candidate, fake, url = alternate(scene, monkeypatch)
    original = path.read_bytes()
    decision = client.get(url)
    assert decision.status_code == 200, decision.text
    d = decision.json()
    assert d["canAccept"] and d["canKeep"] and d["state"] == "review", d
    assert "SDR" in d["actualLabel"] and "2160p" in d["actualLabel"]
    assert (
        client.get("/wash/batches/" + g["batch_id"]).json()["members"][0]["decisionId"] == d["id"]
    )
    inbox = client.get("/reviews/inbox", params={"decisionId": d["id"]})
    assert inbox.status_code == 200, inbox.text
    assert inbox.json()["total"] == 1 and inbox.json()["items"][0]["kind"] == "wash", inbox.text
    assert (
        client.post(
            url,
            json=dict(operationId=str(uuid4()), decisionHash="f" * 64, choice=choice, confirm=True),
        ).status_code
        == 409
    )
    command = dict(
        operationId=str(uuid4()), decisionHash=d["decisionHash"], choice=choice, confirm=True
    )
    assert client.get(url + "/operations/" + command["operationId"]).status_code == 404
    raw = client.post(url, json=command)
    assert raw.status_code == 200, raw.text
    lookup = client.get(url + "/operations/" + command["operationId"])
    assert lookup.json()["operationId"] == raw.json()["operationId"]
    assert client.post(url, json=command).json()["operationId"] == raw.json()["operationId"]
    assert (
        client.post(
            url, json={**command, "choice": "keep" if choice == "accept" else "accept"}
        ).status_code
        == 409
    )
    assert client.get("/reviews/inbox", params={"decisionId": d["id"]}).json()["total"] == 0
    if choice == "accept":
        assert asyncio.run(dispatch.step(engine))
        outcome = client.get("/wash/batches/" + g["batch_id"]).json()
        assert outcome["state"] == "completed", outcome
        assert path.read_bytes() != original and fake.sent == [("rename", "456"), ("move", "456")]
        assert (
            conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == "protected"
        )
        assert (
            conn.execute("SELECT state FROM cloud_file WHERE id=?", (candidate,)).fetchone()[0]
            == "delivered"
        )
    else:
        assert not asyncio.run(dispatch.step(engine))
        assert client.get("/wash/batches/" + g["batch_id"]).json()["state"] == "cancelled"
        assert path.read_bytes() == original and not fake.sent
    assert p.sent == 1
    assert conn.execute("SELECT count(*) FROM wash_review_operation").fetchone()[0] == 1


def test_revoked_identity_or_account_does_not_offer_alt_or_mutate(scene, monkeypatch):
    conn, engine, p, client, path, g, m, candidate, fake, url = alternate(scene, monkeypatch)
    original = path.read_bytes()
    d = client.get(url).json()
    with conn:
        conn.execute("UPDATE cloud_file SET identity_json=NULL WHERE id=?", (candidate,))
    assert not client.get(url).json()["canAccept"]
    assert not client.get("/reviews/inbox", params={"decisionId": d["id"]}).json()["items"]
    assert (
        client.post(
            url,
            json=dict(
                operationId=str(uuid4()),
                decisionHash=d["decisionHash"],
                choice="accept",
                confirm=True,
            ),
        ).status_code
        == 409
    )
    assert not asyncio.run(dispatch.step(engine))
    assert path.read_bytes() == original and p.sent == 1 and not fake.sent


def undo_prepared(runtime, monkeypatch):
    conn, engine, client, path, driver, _, bid = setup(runtime, monkeypatch)
    original = path.read_bytes()
    assert asyncio.run(dispatch.step(engine))
    assert path.read_bytes() != original
    url = "/wash/batches/" + bid
    p = client.post(url + "/undo-preview")
    assert p.status_code == 200, p.text
    assert p.json()["canConfirm"] and p.json()["eligible"] == p.json()["total"] == 1, p.json()
    return conn, engine, client, path, driver, bid, original, url, p.json()


@pytest.mark.parametrize("crash", [False, True])
def test_undo_exact_latest_zero_new_cloud_writes_receipt_and_restart(runtime, monkeypatch, crash):
    conn, engine, client, path, drive, bid, original, url, p = undo_prepared(runtime, monkeypatch)
    changed = path.read_bytes()
    before = drive.sent[:]
    op = consent(p)
    approved = client.post(url + "/undo", json=op)
    assert approved.status_code == 202, approved.text
    uid = approved.json()["id"]
    assert approved.json()["batchType"] == "undo" and approved.json()["originBatchId"] == bid
    assert client.get("/wash/batches/operations/" + op["operationId"]).json()["id"] == uid
    assert client.post(url + "/undo", json=op).json()["id"] == uid
    assert client.post(url + "/undo", json={**op, "operationId": str(uuid4())}).json()["id"] == uid
    from app.application.wash_reservations import require_asset_unreserved
    from app.repositories import write_transaction

    version = conn.execute("SELECT current_version_id FROM media_asset WHERE id='a'").fetchone()[0]
    with write_transaction(conn), pytest.raises(ValueError):
        require_asset_unreserved(conn, "a", version, candidate_id="1")
    assert not client.post(url + "/undo-preview").json()["canConfirm"]
    if crash:
        with monkeypatch.context() as patch:
            patch.setattr(
                replacement,
                "commit",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("fixture crash")),
            )
            assert asyncio.run(dispatch.step(engine))
        assert path.read_bytes() == original
        assert drive.sent == before
        advance_clock(monkeypatch, 120)
    assert asyncio.run(dispatch.step(engine))
    result = client.get("/wash/batches/" + uid).json()
    assert result["state"] == "completed", result
    assert not result["members"][0]["canRestore"]
    assert parse_signed_redirect_url(path.read_text()) == ("/library/A.1080p.mkv", "pc1", "d")
    assert path.read_bytes() == original and path.read_bytes() != changed
    assert drive.sent == before
    assert conn.execute("SELECT state FROM cloud_file WHERE id='got'").fetchone()[0] == "protected"
    assert conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == "delivered"
    assert conn.execute("SELECT count(*) FROM upgrade_receipt").fetchone()[0] == 3
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 1
    assert (
        conn.execute("SELECT count(*) FROM recycle_entry WHERE state='restored'").fetchone()[0] == 1
    )
    assert client.post(url + "/undo-preview").json()["members"][0]["reason"] == "already_replaced"
    assert not client.post("/wash/batches/" + uid + "/undo-preview").json()["canConfirm"]
    assert not asyncio.run(dispatch.step(engine))


def test_undo_changed_protection_rejects_signed_scope(runtime, monkeypatch):
    conn, engine, client, path, drive, bid, _, url, p = undo_prepared(runtime, monkeypatch)
    changed = path.read_bytes()
    advance_clock(monkeypatch, 8 * 24 * 3600)
    assert client.post(url + "/undo", json=consent(p)).status_code == 409
    fresh = client.post(url + "/undo-preview").json()
    assert fresh["members"][0]["reason"] == "protection_expired" and not fresh["canConfirm"], fresh
    assert path.read_bytes() == changed and len(drive.sent) == 2


def test_original_unknown_after_deadline_no_more_reads_or_writes(runtime, monkeypatch):
    conn, engine, client, path, drive, p, bid = setup(runtime, monkeypatch)
    original = path.read_bytes()

    async def no_effect(fid, name, *, authorize_send):
        authorize_send()
        drive.sent.append(("rename", fid))
        raise TimeoutError("unknown original operation")

    drive.rename_file = no_effect
    assert asyncio.run(dispatch.step(engine))
    first = len(drive.reads)
    advance_clock(monkeypatch, 7 * 3600)
    assert asyncio.run(dispatch.step(engine))
    assert (
        client.get("/wash/batches/" + bid).json()["members"][0]["reason"]
        == "original_request_unconfirmed"
    )
    for _ in range(4):
        assert not asyncio.run(dispatch.step(engine))
    assert (
        len(drive.reads) == first
        and drive.sent == [("rename", "obtained")]
        and path.read_bytes() == original
    )
    assert conn.execute("SELECT state FROM organize_plan").fetchone()[0] == "uncertain"
    assert (
        conn.execute("SELECT active FROM cloud_file_reference WHERE kind='upgrade'").fetchone()[0]
        == 1
    )


def test_five_members_latest_only_four_of_five_undo_actual_receipts(library, monkeypatch):
    from app.application.asset_inventory import scan_root
    from app.config import AppPaths
    from app.services.episode_identity.inventory_backfill import backfill_inventory_page
    from test_manual_wash_batches import seed_two_real_episodes

    conn, engine, _, path, client = library
    _, originals = seed_two_real_episodes(
        library,
        monkeypatch,
        phases=("old", "new", "third"),
        series_dir=True,
        numbers=(1, 2, 3, 4, 5),
    )
    fake = ExistingDrive(conn)
    fake.files = {
        r["fid"]: dict(r)
        for r in conn.execute("SELECT * FROM cloud_file WHERE id LIKE '%-cloud-%'")
    }
    monkeypatch.setattr(intake, "provider_for", lambda *_: fake)
    monkeypatch.setattr(dispatch, "INTER_MEMBER_SECONDS", 0)
    engine.drive = lambda _: ({"id": "d"}, fake)
    root = engine.config.inventory["rootId"]

    def republish():
        result = scan_root(conn, root, signing_key=AppPaths.STRM_KEY.read_bytes())
        assert result["status"] == "published", result
        backfill_inventory_page(conn, root, result["id"], checkpoint=lambda: None)

    def authorize_goal(goal, expected):
        req = dict(kind="tv", tmdbId=229192, scope="season", season=1, goal=goal)
        w = client.post("/wash/workspace", json=req).json()
        assert w["plan"]["episodeKeys"] == expected, w
        p = client.post(
            "/wash/preview",
            json=dict(workspace=req, expectedPlanHash=w["planHash"], maxAdditionalBytes=0),
        ).json()
        assert p["canConfirm"], p
        r = client.post("/wash/batches", json=consent(p))
        assert r.status_code == 202, r.text
        return r.json()["id"]

    b = authorize_goal("1080p_sdr_hevc", [f"S01E{n:02}" for n in range(1, 6)])
    for _ in range(5):
        assert asyncio.run(dispatch.step(engine))
        republish()
    first = client.get("/wash/batches/" + b).json()
    assert first["counts"]["completed"] == 5, first
    c = authorize_goal("4k_hdr10_hevc", ["S01E05"])
    assert asyncio.run(dispatch.step(engine))
    republish()
    old_path5 = sorted(originals)[-1]
    c_path = old_path5.read_bytes()
    p = client.post("/wash/batches/" + b + "/undo-preview").json()
    assert p["eligible"] == 4 and p["total"] == 5, p
    assert p["members"][-1]["reason"] == "already_replaced"
    sends = list(fake.sent)
    restored = client.post("/wash/batches/" + b + "/undo", json=consent(p))
    assert restored.status_code == 202, restored.text
    uid = restored.json()["id"]
    for _ in range(4):
        assert asyncio.run(dispatch.step(engine))
    final = client.get("/wash/batches/" + uid).json()
    assert final["counts"]["completed"] == 4, final
    assert all(k.read_bytes() == v for k, v in originals.items() if k != old_path5)
    assert old_path5.read_bytes() == c_path and fake.sent == sends
    c_preview = client.post("/wash/batches/" + c + "/undo-preview").json()
    assert c_preview["eligible"] == 1, c_preview
    c_undo = client.post("/wash/batches/" + c + "/undo", json=consent(c_preview))
    assert c_undo.status_code == 202, c_undo.text
    assert asyncio.run(dispatch.step(engine))
    assert client.get("/wash/batches/" + c_undo.json()["id"]).json()["state"] == "completed"
    assert old_path5.read_bytes() != c_path and old_path5.read_bytes() != originals[old_path5]
    # No cascading A->B->C->B->A via old receipt or by undoing an undo.
    assert not client.post("/wash/batches/" + b + "/undo-preview").json()["canConfirm"]
    assert fake.sent == sends
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 3


def test_undo_source_disappears_after_consent_leaves_current_and_no_repeat(runtime, monkeypatch):
    conn, engine, client, path, drive, bid, _, url, p = undo_prepared(runtime, monkeypatch)
    changed = path.read_bytes()
    approved = client.post(url + "/undo", json=consent(p))
    assert approved.status_code == 202, approved.text
    del drive.files["1"]
    sent = drive.sent[:]
    assert asyncio.run(dispatch.step(engine))
    result = client.get("/wash/batches/" + approved.json()["id"]).json()
    assert (
        result["state"] == "failed"
        and result["members"][0]["reason"] == "protected_file_unavailable"
    ), result
    assert path.read_bytes() == changed and drive.sent == sent
    assert conn.execute("SELECT state FROM cloud_file WHERE id='got'").fetchone()[0] == "delivered"
    assert conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == "unknown"
    assert not client.post(url + "/undo-preview").json()["canConfirm"]
    assert not asyncio.run(dispatch.step(engine))


def test_unknown_cloud_operation_exact_backoff_max_six_and_legacy_guard(runtime, monkeypatch):
    from test_manual_wash_batches import enable, preview
    from app.application.wash_reservations import require_asset_unreserved
    from app.repositories import write_transaction

    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    fake = ExistingDrive(conn)
    engine.drive = lambda _: ({"id": "d"}, fake)
    monkeypatch.setattr(intake, "provider_for", lambda *_: fake)

    async def no_effect(fid, name, *, authorize_send):
        authorize_send()
        fake.sent.append(("rename", fid))
        raise TimeoutError("unknown fixture")

    fake.rename_file = no_effect
    p = preview(runtime, mutate={"deadlineHours": 72})
    bid = client.post("/wash/batches", json=consent(p)).json()["id"]
    before = path.read_bytes()
    assert asyncio.run(dispatch.step(engine))
    for delay in dispatch.OBSERVE_BACKOFF_MINUTES:
        next_at = conn.execute("SELECT next_at FROM wash_member").fetchone()[0]
        assert dispatch.batches._timestamp(next_at) >= dispatch.now() + timedelta(
            minutes=delay - 0.01
        )
        assert not asyncio.run(dispatch.step(engine))
        advance_clock(monkeypatch, delay * 60 + 1)
        assert asyncio.run(dispatch.step(engine))
    assert (
        client.get("/wash/batches/" + bid).json()["members"][0]["reason"]
        == "original_request_unconfirmed"
    )
    assert fake.sent == [("rename", "obtained")] and path.read_bytes() == before
    assert not asyncio.run(dispatch.step(engine))
    with write_transaction(conn), pytest.raises(ValueError):
        require_asset_unreserved(conn, "a", "v", candidate_id="got")


def test_expired_measured_exception_settles_original_without_user_or_cloud(scene, monkeypatch):
    conn, engine, p, client, path, g, m, candidate, fake, url = alternate(scene, monkeypatch)
    old = path.read_bytes()
    d = client.get(url).json()
    assert d["canAccept"]
    advance_clock(monkeypatch, 7 * 3600)
    assert not client.get(url).json()["canAccept"]
    assert not client.get("/reviews/inbox", params={"decisionId": d["id"]}).json()["items"]
    assert asyncio.run(dispatch.step(engine))
    assert client.get("/wash/batches/" + g["batch_id"]).json()["state"] == "failed"
    assert path.read_bytes() == old and p.sent == 1 and not fake.sent


@pytest.mark.parametrize("result", ["success", "crash", "missing", "expired"])
def test_kept_original_retains_latest_undo_and_preserves_retention_on_failure(
    runtime, monkeypatch, result
):
    conn, engine, client, path, drive, bid, original, url, first = undo_prepared(
        runtime, monkeypatch
    )
    entry = conn.execute(
        "SELECT * FROM recycle_entry WHERE receipt_id=(SELECT receipt_id FROM wash_member WHERE batch_id=?)",
        (bid,),
    ).fetchone()
    before = path.read_bytes()
    sent = drive.sent[:]
    keep = client.post(
        "/recycle-entries/" + entry["id"] + "/keep",
        json={
            "operationId": str(uuid4()),
            "version": entry["version"],
        },
    )
    assert keep.status_code == 200, keep.text
    # A changed retention strategy must invalidate the pre-keep consent.
    assert client.post(url + "/undo", json=consent(first)).status_code == 409
    preview = client.post(url + "/undo-preview").json()
    assert preview["eligible"] == 1 and preview["canConfirm"]
    assert client.get(url).json()["members"][0]["canRestore"]
    approved = client.post(url + "/undo", json=consent(preview))
    assert approved.status_code == 202, approved.text
    new_batch = approved.json()["id"]
    if result == "missing":
        del drive.files["1"]
    if result == "expired":
        from app.services.pan115_guard import Pan115TransientError

        async def unavailable(*args, **kwargs):
            raise Pan115TransientError(
                "fixture temporarily unavailable", status_code=503, retry_after=86400
            )

        with monkeypatch.context() as patch:
            patch.setattr(drive, "list_bound_directory", unavailable)
            assert asyncio.run(dispatch.step(engine))
        assert (
            conn.execute("SELECT state FROM recycle_entry WHERE id=?", (entry["id"],)).fetchone()[0]
            == "restoring"
        )
        assert path.read_bytes() == before and drive.sent == sent
        advance_clock(monkeypatch, 25 * 3600)
    if result == "crash":
        with monkeypatch.context() as patch:
            patch.setattr(
                replacement,
                "commit",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("fixture crash")),
            )
            assert asyncio.run(dispatch.step(engine))
        assert path.read_bytes() == original and drive.sent == sent
        advance_clock(monkeypatch, 120)
    assert asyncio.run(dispatch.step(engine))
    new = client.get("/wash/batches/" + new_batch).json()
    current = conn.execute("SELECT * FROM recycle_entry WHERE id=?", (entry["id"],)).fetchone()
    assert current["due_at"] == entry["due_at"] and drive.sent == sent
    if result in {"missing", "expired"}:
        assert new["state"] == "failed" and path.read_bytes() == before
        assert current["state"] == "kept"
        assert conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == (
            "unknown" if result == "missing" else "protected"
        )
        # Expired *undo* consent returns the entry to its previous kept state.
        # Its original 7-day retention window is still intact and a fresh
        # independent preview may be eligible, never the expired authority.
        assert client.post(url + "/undo-preview").json()["canConfirm"] == (result == "expired")
    else:
        assert new["state"] == "completed" and path.read_bytes() == original
        assert current["state"] == "restored"
        assert conn.execute("SELECT count(*) FROM upgrade_receipt").fetchone()[0] == 3
        assert not client.post(url + "/undo-preview").json()["canConfirm"]
    assert not asyncio.run(dispatch.step(engine))


def test_terminal_unknown_blocks_other_source_before_any_provider_read(runtime, monkeypatch):
    from app.resource_catalog import ResourceCatalog

    conn, engine, client, path, _ = runtime
    # One independent, not yet checked cold source. Its id must become
    # unusable as soon as a previous exact asset is reserved.
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    resource, _ = ResourceCatalog(conn).ingest(
        "telegram", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/other-source-fixture"
    )
    ResourceCatalog(conn).bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )
    req = {"kind": "movie", "tmdbId": 13, "scope": "movie", "goal": "4k_hdr10_hevc"}
    (cold,) = client.post("/wash/catalog-sources", json=req).json()["items"]
    assert cold["canCheck"] is False and cold["disabledReason"] == "execution_disabled"
    (reuse,) = client.post("/wash/workspace", json=req).json()["sources"]
    conn, engine, client, path, fake, _, bid = setup(runtime, monkeypatch)
    original = path.read_bytes()

    async def no_effect(fid, name, *, authorize_send):
        authorize_send()
        fake.sent.append(("rename", fid))
        raise TimeoutError("fixture original operation unknown")

    fake.rename_file = no_effect
    assert asyncio.run(dispatch.step(engine))
    advance_clock(monkeypatch, 7 * 3600)
    assert asyncio.run(dispatch.step(engine))
    assert (
        client.get("/wash/batches/" + bid).json()["members"][0]["reason"]
        == "original_request_unconfirmed"
    )
    reads = fake.reads[:]
    workspace = client.post("/wash/workspace", json=req).json()
    assert workspace["sources"] == [] and workspace["plan"]["episodeKeys"] == []
    assert workspace["plan"]["retainedMembers"] == [
        {"episodeKey": "movie", "reason": "original_request_unconfirmed"}
    ]
    assert (
        client.post(
            "/wash/workspace", json={**req, "mode": "custom", "sourceIds": [reuse["id"]]}
        ).status_code
        == 409
    )
    assert client.post("/wash/catalog-sources", json=req).json()["items"] == []
    body = dict(workspace=req, sourceId=cold["id"], operationId=str(uuid4()), confirm=True)
    result = client.post("/wash/source-manifest", json=body)
    assert result.status_code == 409 and result.json()["detail"] == "本次核实未发起，请重新查看资源"
    assert not conn.execute("SELECT 1 FROM wash_source_check").fetchone()
    assert (
        fake.reads == reads
        and fake.sent == [("rename", "obtained")]
        and path.read_bytes() == original
    )


def test_native_cold_source_rechecks_exact_asset_reservation_at_socket(runtime, monkeypatch):
    from app.application import manual_wash_discovery as discovery
    from app.contracts.manual_wash import WashConsent, WashManifestRequest
    from app.resource_catalog import ResourceCatalog
    from app.services import wash_request_fence as fence
    from test_manual_wash_native_pipeline import native
    from test_manual_wash_batches import enable, preview

    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "telegram", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/other-race-fixture"
    )
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )
    req = {"kind": "movie", "tmdbId": 13, "scope": "movie", "goal": "4k_hdr10_hevc"}
    (cold,) = client.post("/wash/catalog-sources", json=req).json()["items"]
    assert cold["canCheck"]
    prepared = preview(runtime)
    accepted = []
    requests = []
    captured = fence.capture_wash_request

    def intercept(*args):
        original = captured(*args)
        assert original

        def check():
            # Actual concurrent consent is committed while this explicit source
            # request is waiting in the account queue. Its exact asset is now
            # reserved; no provider GET may cross the physical boundary.
            cfg, folder = intake.context(engine)
            accepted.append(
                intake.batches.authorize(
                    conn,
                    WashConsent.model_validate(consent(prepared)),
                    cfg,
                    folder,
                    True,
                ).id
            )
            original()

        return check

    monkeypatch.setattr(fence, "capture_wash_request", intercept)

    def wire(request):
        requests.append(request)
        raise AssertionError("reserved asset must stop cold source at boundary")

    body = dict(workspace=req, sourceId=cold["id"], operationId=str(uuid4()), confirm=True)
    before = path.read_bytes()

    async def run():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda _: ({"id": "d", "kind": "pan115"}, provider)
        try:
            with pytest.raises(ValueError, match="核查范围"):
                await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
        finally:
            await coordinator.close()

    asyncio.run(run())
    assert len(accepted) == 1 and requests == [] and path.read_bytes() == before
    assert (
        conn.execute(
            "SELECT result_json FROM wash_source_check WHERE operation_id=?", (body["operationId"],)
        ).fetchone()[0]
        is None
    )
    replay = client.post("/wash/source-manifest", json=body)
    assert replay.status_code == 409 and replay.json()["detail"] != "本次核实未发起，请重新查看资源"
    assert client.get("/wash/batches/" + accepted[0]).json()["counts"]["queued"] == 1

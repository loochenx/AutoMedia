"""Synthetic real batch -> actual guarded replacement -> signed STRM receipt."""

import asyncio
from datetime import timedelta
import json
from pathlib import PurePosixPath
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from app.application import (
    manual_wash_batches as batches,
    manual_wash_dispatch as dispatch,
    manual_wash as planning,
    replacement,
)
from app.application.verified_media_specs import (
    current_fingerprint,
    record_inspected_tracks,
    exact_dimensions,
)
from app.services.pan115 import CloudFile
from app.services.pan115_guard import Pan115TransientError
from app.services.strm import parse_signed_redirect_url
from test_manual_wash_batches import runtime as _runtime, preview, consent, enable
from test_v6_upgrades import library as _library, acquisition_scope as _acquisition_scope, cmd
from test_v6_verified_media_specs import media
from test_manual_wash_workspace import MOVIE, GOAL

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)
acquisition_fixture = pytest.fixture(name="acquisition_scope")(_acquisition_scope.__wrapped__)
runtime_fixture = pytest.fixture(name="runtime")(_runtime.__wrapped__)


class ExistingDrive:
    wash_fence_supported = True

    def __init__(self, conn):
        self.files = {
            r["fid"]: dict(r)
            for r in conn.execute("SELECT * FROM cloud_file WHERE id IN ('1','got')")
        }
        self.sent = []
        self.reads = []
        self.fail_after = None
        self.before_send = None
        self.after_send = None

    async def _get_dir_id(self, path, *, fresh):
        assert fresh is True
        return "cid:" + path

    async def list_bound_directory(self, path, cid, *, max_items):
        assert cid == "cid:" + path and max_items == dispatch.MAX_DIRECTORY_FILES + 1
        self.reads.append(path)
        return [
            CloudFile(
                f["fid"],
                PurePosixPath(f["path"]).name,
                f["path"],
                f["size"],
                False,
                pickcode=f["pickcode"],
                parent_id=cid,
            )
            for f in self.files.values()
            if str(PurePosixPath(f["path"]).parent) == path
        ]

    async def rename_file(self, fid, name, *, authorize_send):
        if self.before_send:
            self.before_send()
        authorize_send()
        self.sent.append(("rename", fid))
        self.files[fid]["path"] = str(PurePosixPath(self.files[fid]["path"]).with_name(name))
        if self.fail_after == "rename":
            self.fail_after = None
            raise TimeoutError("synthetic lost rename response")
        if self.after_send:
            self.after_send()

    async def move_file_id(self, fid, cid, *, authorize_send):
        if self.before_send:
            self.before_send()
        authorize_send()
        self.sent.append(("move", fid))
        self.files[fid]["path"] = (
            cid.removeprefix("cid:") + "/" + PurePosixPath(self.files[fid]["path"]).name
        )
        if self.fail_after == "move":
            self.fail_after = None
            raise Pan115TransientError(
                "synthetic lost move response", status_code=503, retry_after=172800
            )
        if self.after_send:
            self.after_send()

    async def offload(self, *a, **kw):
        raise AssertionError("existing-file dispatch must never offload")

    async def walk_share(self, *a, **kw):
        raise AssertionError("existing-file dispatch must never visit share")


def setup(runtime, monkeypatch):
    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    monkeypatch.setattr(dispatch, "INTER_MEMBER_SECONDS", 0)
    fake = ExistingDrive(conn)
    engine.drive = lambda drive: ({"id": "d"}, fake)
    monkeypatch.setattr("app.application.manual_wash_acquisition.provider_for", lambda *_: fake)
    p = preview(runtime)
    r = client.post("/wash/batches", json=consent(p))
    assert r.status_code == 202, r.text
    return conn, engine, client, path, fake, p, r.json()["id"]


def advance_clock(monkeypatch, seconds):
    future = batches.now_utc() + timedelta(seconds=seconds)
    monkeypatch.setattr(batches, "now_utc", lambda: future)


def assert_success(conn, client, path, drive, batch):
    r = client.get("/wash/batches/" + batch).json()
    assert r["state"] == "completed", r
    assert r["counts"]["completed"] == 1 and r["members"][0]["receiptId"]
    assert r["protectionUntil"]
    assert r["members"][0]["canRestore"], str(r["members"][0]["restoreReason"])
    file = conn.execute("SELECT * FROM cloud_file WHERE id='got'").fetchone()
    assert file["state"] == "delivered" and file["path"] == drive.files["obtained"]["path"]
    assert parse_signed_redirect_url(path.read_text()) == (file["path"], file["pickcode"], "d")
    assert conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == "protected"
    assert drive.files["1"]["path"] == "/library/A.1080p.mkv"
    assert (
        conn.execute(
            "SELECT count(*) FROM recycle_entry WHERE receipt_id=? AND state='protected'",
            (r["members"][0]["receiptId"],),
        ).fetchone()[0]
        == 1
    )
    assert exact_dimensions(conn, "got") == (3840, 2160)
    assert planning._format(conn, "got").dynamic == "HDR10"
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 1
    assert drive.sent == [("rename", "obtained"), ("move", "obtained")]
    assert not conn.execute("SELECT 1 FROM wash_member WHERE lease_token IS NOT NULL").fetchone()
    assert not conn.execute("SELECT 1 FROM upgrade_rule").fetchone()


def test_actual_existing_dispatch_single_conditional_consent(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    assert asyncio.run(dispatch.step(engine))
    assert_success(conn, client, path, driver, batch)
    assert not asyncio.run(dispatch.step(engine))
    replay = client.post("/wash/batches", json=consent(p))
    assert replay.json()["id"] == batch and replay.json()["state"] == "completed"
    assert driver.sent == [("rename", "obtained"), ("move", "obtained")]


def test_restart_after_lost_rename_never_reissues(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    before = path.read_bytes()
    driver.fail_after = "rename"
    assert asyncio.run(dispatch.step(engine))
    assert client.get("/wash/batches/" + batch).json()["state"] == "waiting"
    assert driver.sent == [("rename", "obtained")] and before == path.read_bytes()
    row = conn.execute("SELECT * FROM cloud_operation").fetchone()
    assert row["state"] == "submitting" and json.loads(row["request_json"])["sentAt"]
    assert not asyncio.run(dispatch.step(engine))
    advance_clock(monkeypatch, 120)
    assert asyncio.run(dispatch.step(engine))
    assert_success(conn, client, path, driver, batch)


def test_restart_after_strm_atomic_write_before_receipt_never_rewrites(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    old = path.read_bytes()
    original = replacement.commit
    with monkeypatch.context() as fault:
        fault.setattr(
            replacement,
            "commit",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("synthetic crash")),
        )
        assert asyncio.run(dispatch.step(engine))
    assert path.read_bytes() != old and driver.sent == [
        ("rename", "obtained"),
        ("move", "obtained"),
    ]
    assert client.get("/wash/batches/" + batch).json()["state"] == "waiting"
    assert (
        conn.execute("SELECT count(*) FROM local_mutation_intent WHERE state='applied'").fetchone()[
            0
        ]
        == 1
    )
    inode = path.stat().st_ino
    from app.application.asset_inventory import scan_root
    from app.config import AppPaths

    result = scan_root(
        conn, engine.config.inventory["rootId"], signing_key=AppPaths.STRM_KEY.read_bytes()
    )
    assert (result["status"], result["reason"]) == ("rejected", "local_mutation_pending")
    assert (
        conn.execute("SELECT current_version_id FROM media_asset WHERE id='a'").fetchone()[0] == "v"
    )
    advance_clock(monkeypatch, 7 * 3600)
    assert asyncio.run(dispatch.step(engine))
    assert_success(conn, client, path, driver, batch)
    assert path.stat().st_ino == inode
    assert (
        conn.execute("SELECT count(*) FROM local_mutation_intent WHERE state='applied'").fetchone()[
            0
        ]
        == 1
    )
    assert replacement.commit is original


def test_last_socket_checks_actual_old_strm_and_no_issued_operation(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    assert not client.get("/reviews?scope=upgrade").json()
    previous = {
        r[0]
        for r in conn.execute(
            "SELECT i.id FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id WHERE r.state='preview'"
        )
    }
    driver.before_send = lambda: path.write_bytes(b"external synthetic edit")
    assert asyncio.run(dispatch.step(engine))
    assert not driver.sent and path.read_bytes() == b"external synthetic edit"
    r = client.get("/wash/batches/" + batch).json()
    assert r["state"] == "failed", r
    assert conn.execute("SELECT state FROM cloud_file WHERE id='1'").fetchone()[0] == "delivered"
    assert not conn.execute("SELECT 1 FROM recycle_entry").fetchone()
    assert {r["id"] for r in client.get("/reviews?scope=upgrade").json()} <= previous


def test_provider_retry_after_not_shortened_or_reissued(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    driver.fail_after = "move"
    old = path.read_bytes()
    assert asyncio.run(dispatch.step(engine))
    row = conn.execute("SELECT next_at FROM wash_member").fetchone()
    assert batches._timestamp(row[0]) >= batches.now_utc() + timedelta(hours=47, minutes=59)
    assert (
        driver.sent == [("rename", "obtained"), ("move", "obtained")] and path.read_bytes() == old
    )
    advance_clock(monkeypatch, 7200)
    assert not asyncio.run(dispatch.step(engine))
    assert path.read_bytes() == old
    advance_clock(monkeypatch, 180000)
    assert asyncio.run(dispatch.step(engine))
    r = client.get("/wash/batches/" + batch).json()
    assert r["state"] == "failed" and r["members"][0]["reason"] == "original_request_unconfirmed"
    assert (
        driver.sent == [("rename", "obtained"), ("move", "obtained")] and path.read_bytes() == old
    )
    assert conn.execute("SELECT state FROM cloud_file WHERE id='got'").fetchone()[0] == "unknown"


def test_legacy_forward_reverse_and_parallel_conflicts(runtime, monkeypatch):
    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    # Create a genuinely selectable existing legacy preview before wash consent.
    raw = client.post(
        "/upgrade-runs",
        json=cmd(
            policy=dict(kind="movie", tmdbId=13, resolution=2160, dynamic=["HDR"], codec="H.265")
        ),
    ).json()
    key = raw["id"]
    items = client.get("/upgrade-runs/" + key).json()["items"]
    item = items[0]
    body = cmd(1, items=[dict(id=item["id"], versionId=item["version_id"], fileId="got")])
    accepted = client.post("/wash/batches", json=consent(p))
    assert accepted.status_code == 202, accepted.text
    rejected = client.post("/upgrade-runs/" + key + "/confirm", json=body)
    assert rejected.status_code == 409, rejected.text
    assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    # Stopping an untouched batch returns the reservation; legacy can now
    # authorize on its own current evidence. Old signed W2 preview cannot overlap.
    cancel = client.post(
        "/wash/batches/" + accepted.json()["id"] + "/cancel",
        json=dict(operationId=str(uuid4()), confirm=True),
    )
    assert cancel.status_code == 200, cancel.text
    newer = preview(runtime)
    legacy = client.post("/upgrade-runs/" + key + "/confirm", json=body)
    assert legacy.status_code == 202, legacy.text
    assert client.post("/wash/batches", json=consent(newer)).status_code == 409
    assert conn.execute("SELECT count(*) FROM organize_plan").fetchone()[0] == 1


def test_two_claimants_lease_one_member(runtime, monkeypatch):
    import sqlite3

    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    barrier = Barrier(2)

    def claim():
        own = sqlite3.connect(db, timeout=10)
        own.row_factory = sqlite3.Row
        try:
            barrier.wait(timeout=5)
            return dispatch._claim(own, engine.config.inventory)
        finally:
            own.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [f.result(timeout=10) for f in (pool.submit(claim), pool.submit(claim))]
    assert sum(x is not None for x in (a, b)) == 1
    assert not driver.sent


@pytest.mark.parametrize("width,height,goal", [(7680, 4320, GOAL), (2560, 1440, "1080p_sdr_hevc")])
def test_exact_dimensions_prevent_bucket_downgrade(runtime, monkeypatch, width, height, goal):
    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    # Synthetic first observation of higher resolution, with a prior signed
    # physical artifact and original immutable receipt unchanged.
    conn.execute("DELETE FROM media_specs_evidence WHERE file_id='1'")
    conn.commit()
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media(width, height))
    fmt = planning._format(conn, "1")
    assert (fmt.long_edge, fmt.short_edge) == (width, height) and not planning._eligible(fmt, goal)
    response = client.post("/wash/workspace", json={**MOVIE, "goal": goal}).json()
    assert not response["plan"]["episodeKeys"]
    assert response["plan"]["retainedMembers"] == [
        {"episodeKey": "movie", "reason": "quality_protected"}
    ]
    assert response["inventory"]["quality"][0]["label"].startswith(f"{width}×{height}")
    conn.execute(
        "DELETE FROM media_specs_evidence WHERE file_id='1' AND method='coded_dimensions_v1'"
    )
    conn.commit()
    # A historical coarse bucket alone never establishes downgrade safety.
    assert planning._format(conn, "1") is None
    unknown = client.post("/wash/workspace", json={**MOVIE, "goal": goal}).json()
    assert unknown["inventory"]["unverified"] == 1
    assert unknown["plan"]["retainedMembers"] == [
        {"episodeKey": "movie", "reason": "specs_unverified"}
    ]


def test_confirmed_missing_local_artifact_changes_scope_not_silent_shrink(runtime, monkeypatch):
    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    path.unlink()
    w = client.post("/wash/workspace", json={**MOVIE, "goal": GOAL}).json()
    assert w["inventory"]["present"] == 0 and w["inventory"]["missing"] == 1
    assert not w["plan"]["episodeKeys"]
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()


def test_stop_operation_lookup_does_not_infer_from_batch_state(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    unknown = str(uuid4())
    assert asyncio.run(dispatch.step(engine))
    base = f"/wash/batches/{batch}"
    assert client.get(base + "/cancel-operations/" + unknown).status_code == 404
    op = dict(operationId=unknown, confirm=True)
    r = client.post(base + "/cancel", json=op)
    assert r.status_code == 200 and r.json()["state"] == "completed"
    receipt = client.get(base + "/cancel-operations/" + unknown).json()
    assert (
        receipt["outcome"] == "nothing_to_stop"
        and receipt["stopped"] == 0
        and receipt["queuedRemaining"] == 0
    )
    assert receipt["batchId"] == batch
    assert client.get(base + "/cancel-operations/" + str(uuid4())).status_code == 404


def test_parallel_legacy_and_new_confirm_only_one_owner(runtime, monkeypatch):
    import sqlite3
    from app.repositories import write_transaction
    from app.contracts.manual_wash import WashConsent

    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    run = client.post(
        "/upgrade-runs",
        json=cmd(
            policy=dict(kind="movie", tmdbId=13, resolution=2160, dynamic=["HDR"], codec="H.265")
        ),
    ).json()["id"]
    item = client.get("/upgrade-runs/" + run).json()["items"][0]
    cfg = engine.config.inventory
    folder = engine.config.localMediaRoot
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    barrier = Barrier(2)

    def attempt(batch):
        own = sqlite3.connect(db, timeout=10)
        own.row_factory = sqlite3.Row
        own.execute("PRAGMA foreign_keys=ON")
        try:
            barrier.wait(timeout=5)
            if batch:
                batches.authorize(own, WashConsent.model_validate(consent(p)), cfg, folder, True)
            else:
                with write_transaction(own):
                    replacement.authorize(
                        own,
                        run,
                        1,
                        [dict(id=item["id"], versionId=item["version_id"], fileId="got")],
                        cfg["rootId"],
                    )
            return True
        except ValueError:
            return False
        finally:
            own.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        one, two = workers.submit(attempt, True), workers.submit(attempt, False)
        assert int(one.result(timeout=15)) + int(two.result(timeout=15)) == 1
    assert (
        conn.execute("SELECT count(*) FROM wash_batch").fetchone()[0]
        + conn.execute("SELECT count(*) FROM organize_plan").fetchone()[0]
        == 1
    )


def test_cancel_actual_stopped_receipt_is_stable_on_replay(runtime, monkeypatch):
    conn, engine, client, path, driver, p, batch = setup(runtime, monkeypatch)
    stop = dict(operationId=str(uuid4()), confirm=True)
    base = "/wash/batches/" + batch
    response = client.post(base + "/cancel", json=stop)
    assert response.status_code == 200 and response.json()["state"] == "cancelled"
    lookup = client.get(base + "/cancel-operations/" + stop["operationId"])
    assert lookup.status_code == 200 and lookup.json()["stopped"] == 1
    assert lookup.json()["outcome"] == "stopped" and lookup.json()["activeRemaining"] == 0
    assert client.post(base + "/cancel", json=stop).status_code == 200
    assert client.get(base + "/cancel-operations/" + stop["operationId"]).json() == lookup.json()
    assert not driver.sent

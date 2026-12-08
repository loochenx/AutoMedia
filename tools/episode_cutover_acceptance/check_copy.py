import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timedelta, timezone

from app.db import Database
from app.application.delivery_reservation import (
    DeliveryReservationService,
    DeliveryReservationError,
)

root = Path(sys.argv[1])
db = root / "automedia.sqlite"


def connect():
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    con.execute("pragma foreign_keys=on")
    return con


def rows(con, sql):
    return list(map(tuple, con.execute(sql)))


def saved(con):
    return {
        table: rows(con, sql)
        for table, sql in {
            "tasks": "select id,subscription_id,tmdb_id,season,episode from pipeline_task order by id",
            "archive": "select id,state,updated_at,delivery_context_json,cloud_path,local_strm_path,cloud_file_id,pickcode,delivery_receipt_id,delivery_intent_id from pipeline_task where state in ('completed','adopted','cancelled') order by id",
            "reservations": "select * from delivery_reservation order by id",
            "guards": "select * from delivery_transfer_submit_guard order by transfer_job_id",
            "transfers": "select * from transfer_job order by id",
            "receipts": "select * from asset_delivery_receipt order by id",
            "versions": "select * from asset_version order by id",
            "failed_job": "select id,state,failure_code,created_at,updated_at,completed_at from job_run where id='fixture-retired-failed'",
        }.items()
    }


if sys.argv[2] == "boot":
    import subprocess
    import time
    import urllib.request
    import secrets

    env = {
        **os.environ,
        "AUTOMEDIA_DATA_DIR": str(root),
        "AUTOMEDIA_DISABLE_WORKER": "true",
        "AUTOMEDIA_ADMIN_PASSWORD": secrets.token_urlsafe(32),
    }
    env.update(
        {
            key.replace("AUTOMEDIA_", "MEDIAAUTO_"): value
            for key, value in env.items()
            if key.startswith("AUTOMEDIA_")
        }
    )
    process = subprocess.Popen([sys.executable, "-m", "app.main"], env=env)
    try:
        for attempt in range(60):
            if process.poll() is not None:
                raise RuntimeError("application exited before readiness")
            try:
                with urllib.request.urlopen(
                    "http://127.0.0.1:1158/readyz?local=true", timeout=2
                ) as response:
                    if json.load(response)["ready"]:
                        break
            except OSError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("upgraded application did not reach /readyz")
    finally:
        process.terminate()
        process.wait(timeout=20)
    con = connect()
    assert rows(con, "SELECT sum(submit_attempt_count) FROM delivery_reservation") == [(1,)]
    print("Container application /readyz passed after restart")
    sys.exit()
if sys.argv[2] == "crash":
    con = connect()

    def killer(stmt):
        if stmt.startswith("UPDATE pipeline_task SET delivery_context_json="):
            os._exit(73)

    con.set_trace_callback(killer)
    Database.run_migrations(con)
    raise AssertionError("migration interruption not reached")
if sys.argv[2] == "before":
    con = connect()
    assert not rows(con, "select version from schema_migration where version like 'v117_%'")
    (root / "before.json").write_text(json.dumps(saved(con), default=str))
    print("pre-upgrade snapshot saved")
    sys.exit()
con = connect()
assert json.dumps(saved(con), default=str) == (root / "before.json").read_text()
con.close()
sys.path.insert(0, "/app/tools")
from nas_migration import migrate, preflight, read_receipt

revision = "c" * 40
proof = preflight(root, revision, "v4.0.51")
assert "v118_retire_size_relay_jobs" in proof.pendingMigrations
if sys.argv[2] == "interrupt-committed":
    assert proof.state == "ready" and read_receipt(root) is None
    initialize = Database.initialize

    def stop_after_commit():
        initialize()
        os._exit(74)

    Database.initialize = stop_after_commit
    migrate(root, revision, "v4.0.51")
    raise AssertionError("live migration interruption not reached")

assert proof.state == "blocked" and proof.nextStep == "resume_target"
assert read_receipt(root).stage == "apply"
receipt = migrate(root, revision, "v4.0.51")
assert receipt.state == "succeeded" and receipt.resumed and receipt.pendingMigrations == proof.pendingMigrations
assert read_receipt(root) == receipt
con = connect()
converted = saved(con)
assert json.dumps(converted, default=str) == (root / "before.json").read_text()
assert rows(con, "SELECT id,state,retired_at IS NOT NULL FROM job_run WHERE id LIKE 'fixture-retired-%' ORDER BY id") == [
    ("fixture-retired-failed", "failed", 1),
    ("fixture-retired-running", "cancelled", 1),
]
assert rows(con, "SELECT stage,from_state,to_state FROM job_event WHERE job_id='fixture-retired-running'") == [
    ("retired", "running", "cancelled"),
]
(archived_path,) = rows(
    con, "SELECT local_strm_path FROM pipeline_task WHERE state='completed' AND media_kind='tv'"
)[0]
assert (
    hashlib.sha256(Path(archived_path).read_bytes()).hexdigest()
    == (root / "historical" / "archive.sha256").read_text()
)
baseline = tuple(con.iterdump())
Database.run_migrations(con)
assert tuple(con.iterdump()) == baseline
assert rows(
    con, "SELECT delivery_hold_reason FROM pipeline_task WHERE tmdb_id=123456 AND episode=4"
) == [("identity_coordinates_review",)]
assert rows(con, "PRAGMA foreign_key_check") == []
assert rows(con, "PRAGMA integrity_check") == [("ok",)]
assert rows(
    con,
    "select json_extract(delivery_context_json,'$.output_episode') from pipeline_task where tmdb_id=987654 and state='pending_search'",
) == [(54,)]
assert rows(
    con,
    "select count(*) from pipeline_task where tmdb_id=123456 and episode in (1,2) and json_extract(delivery_context_json,'$.schema')=2",
) == [(2,)]
from app.contracts.episode_source import OriginalFileObservation
from app.services.episode_identity.files import resolve_file_coordinates
from app.services.episode_identity.manual_preview import work_titles

with con:
    con.execute("BEGIN")
    work = con.execute(
        "SELECT series_id FROM episode_external_series WHERE tmdb_id=229192"
    ).fetchone()[0]
    files = [
        OriginalFileObservation(str(index), f"沧元图 {number}.mkv", 4096)
        for index, number in enumerate(("总第 54 集", "第 2 季第 1 集"))
    ]
    continuous, seasonal = resolve_file_coordinates(con, work, files, work_titles(con, work))
    assert continuous.state == seasonal.state == "resolved" and len(continuous.episode_ids) == 1
    assert continuous.episode_ids == seasonal.episode_ids
from app.services.episode_identity.candidates import candidate_proof

picked = con.execute("SELECT * FROM pipeline_task WHERE tmdb_id=123456 AND episode=5").fetchone()
assert picked["state"] == "pending_transfer"
candidate = con.execute(
    "SELECT * FROM resource_candidate WHERE id=?", (picked["selected_candidate_id"],)
).fetchone()
with con:
    con.execute("BEGIN")
    assert candidate_proof(con, dict(picked), dict(candidate)).targets == (
        json.loads(picked["delivery_context_json"])["episode_identity_id"],
    )
assert rows(
    con, "SELECT state,selected_candidate_id FROM pipeline_task WHERE tmdb_id=123456 AND episode=6"
) == [("pending_search", None)]
from app.contracts.delivery_reservation import ReservationRequest
from app.domain import resource_share_hash

fresh = sqlite3.connect(":memory:")
fresh.row_factory = sqlite3.Row
con.backup(fresh)
with fresh:
    fresh.execute("BEGIN")
    proof = candidate_proof(fresh, dict(picked), dict(candidate))
reservation = fresh.execute(
    "SELECT * FROM delivery_reservation WHERE id=?", (picked["delivery_reservation_id"],)
).fetchone()
assert reservation["phase"] == "bound" and reservation["submit_attempt_count"] == 0
reserver = DeliveryReservationService(fresh)
request = ReservationRequest(
    picked["id"],
    reservation["root_id"],
    reservation["binding_version"],
    reservation["drive_id"],
    "tv",
    picked["tmdb_id"],
    1,
    5,
    resource_share_hash(candidate["url"]),
)
reused = reserver.reserve(request, identity_proof=proof)
assert (
    reused.reservation.id == reservation["id"]
    and reused.reservation.transfer_job_id == reservation["transfer_job_id"]
)
fresh.close()
service = DeliveryReservationService(con)
r = con.execute("select * from delivery_reservation where submit_attempt_count=1").fetchone()


def restart():
    global con, service
    con.close()
    con = connect()
    service = DeliveryReservationService(con)


def check_no_submit():
    decision = service.authorize_submit(
        r["id"],
        r["owner_task_id"],
        "after-restart",
        lease_until=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    assert decision.action != "submit_once"
    try:
        service.assert_submit_active(r["id"], r["owner_task_id"])
    except DeliveryReservationError:
        pass
    else:
        raise AssertionError("acquired a second submit permission")


restart()
check_no_submit()
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from app.config import AppConfig, AppPaths
from app.db import SubscriptionRepo, CloudDriveRepo
from app.services.pipeline import PipelineEngine
from app.services.pan115 import CloudFile

task_id = r["owner_task_id"]
base = json.loads(
    con.execute(
        "SELECT delivery_context_json FROM pipeline_task WHERE id=?", (task_id,)
    ).fetchone()[0]
)
AppPaths.STRM_KEY = root / "historical" / "strm-sign.key"
config = AppConfig(
    tempDir=base["temp_root"],
    targetDir=base["cloud_root"],
    localMediaRoot=base["local_root"],
    redirectBaseURL=base["redirect_base_url"],
    assetDelivery={
        "enabled": True,
        "driveId": base["drive_id"],
        "scope": "all",
        "rootId": base["root_id"],
    },
    inventory={
        "source": "filesystem",
        "rootId": base["root_id"],
        "bindingVersion": base["binding_version"],
    },
)
engine = PipelineEngine(
    con, SubscriptionRepo(con), CloudDriveRepo(con), config, None, SimpleNamespace(send=AsyncMock())
)
file = {
    "id": "received-2",
    "name": "普通剧集.S01E02.mkv",
    "path": base["transfer_target_dir"] + "/普通剧集.S01E02.mkv",
    "pickcode": "fixture-pc",
    "size": 4096,
}
client = SimpleNamespace(
    get_dir_id=AsyncMock(return_value="0123"),
    share_receive_status=AsyncMock(return_value={"state": "not_found"}),
    offload=AsyncMock(side_effect=AssertionError("second submission")),
    list=AsyncMock(
        return_value=[
            CloudFile(
                file["id"],
                file["name"],
                file["path"],
                file["size"],
                False,
                pickcode=file["pickcode"],
            )
        ]
    ),
)
engine._drive = lambda identifier: ({"id": identifier}, client)
stage = engine.transfer

asyncio.run(stage._confirm_transfer(engine.store.get_task(task_id)))
assert not engine.store.get_transfer(r["transfer_job_id"])["provider_receive_id"]
retried = engine.retry_task(task_id)
assert retried["state"] == "transferring" and retried["transfer_job_id"] == r["transfer_job_id"]
from app.services.episode_identity.rematch import has_execution_evidence, rematch_task

assert has_execution_evidence(con, task_id)
with con:
    con.execute("BEGIN IMMEDIATE")
    assert rematch_task(con, task_id, engine.store)[1] is None
assert rows(
    con,
    "select detail_code from episode_identity_review where reason='identity_coordinates_review'",
) == [("native_coordinate_withdrawn",)]
stamp = con.execute(
    "select authorized_at from delivery_transfer_submit_guard where transfer_job_id=?",
    (r["transfer_job_id"],),
).fetchone()[0]
client.share_receive_status.return_value = {
    "state": "completed",
    "providerReceiveId": "late-fixture-receipt",
    "providerTargetCid": "0123",
    "recordAt": stamp,
    "providerFileRefs": [file],
}
# A definitive rejection and a non-unique history both keep the consumed permit.
for status, expected in (
    (
        {"reason": "original_request_ambiguous", "state": "unknown"},
        "identity_original_transfer_review",
    ),
    ({**client.share_receive_status.return_value, "state": "failed"}, "original_transfer_failed"),
):
    fork = sqlite3.connect(":memory:")
    fork.row_factory = sqlite3.Row
    con.backup(fork)
    test_engine = PipelineEngine(
        fork,
        SubscriptionRepo(fork),
        CloudDriveRepo(fork),
        config,
        None,
        SimpleNamespace(send=AsyncMock()),
    )
    readonly = SimpleNamespace(
        get_dir_id=AsyncMock(return_value="0123"),
        share_receive_status=AsyncMock(return_value=status),
        offload=AsyncMock(side_effect=AssertionError("duplicate transfer")),
    )
    test_engine._drive = lambda identifier: ({"id": identifier}, readonly)
    asyncio.run(test_engine.transfer._confirm_transfer(test_engine.store.get_task(task_id)))
    stopped = test_engine.store.get_task(task_id)
    assert expected in (stopped["failure_code"], stopped["delivery_hold_reason"])
    assert (
        fork.execute("SELECT sum(submit_attempt_count) FROM delivery_reservation").fetchone()[0]
        == 1
    )
    readonly.offload.assert_not_awaited()
    fork.close()
asyncio.run(stage._confirm_transfer(engine.store.get_task(task_id)))
original = engine.store.get_transfer(r["transfer_job_id"])
assert (
    original["id"] == r["transfer_job_id"]
    and original["provider_receive_id"] == "late-fixture-receipt"
)
assert (
    original["state"] == "completed"
    and engine.store.get_task(task_id)["failure_code"] == "file_identity_unconfirmed"
)
assert client.share_receive_status.await_count == 2
client.offload.assert_not_awaited()
failed = engine.store.get_task(task_id)
try:
    engine.retry_task(task_id)
except ValueError as exc:
    assert "指认文件" in str(exc)
else:
    raise AssertionError("original file review was bypassed")
confirmed = asyncio.run(
    engine.transfer_recovery.confirm(
        task_id,
        file["id"],
        task_version=failed["updated_at"],
        transfer_version=original["updated_at"],
    )
)
assert confirmed["state"] == "pending_organize" and confirmed["cloud_file_id"] == file["id"]
assert (
    con.execute(
        "select count(*) from episode_task_file_evidence where task_id=?", (task_id,)
    ).fetchone()[0]
    == 1
)
client.offload.assert_not_awaited()
key = str(uuid4())
service.record_outcome(r["id"], r["transfer_job_id"], key, "completed")
restart()
service.record_outcome(r["id"], r["transfer_job_id"], key, "completed")
check_no_submit()
assert rows(con, "select sum(submit_attempt_count),count(*) from delivery_reservation") == [(1, 2)]
assert rows(con, "select count(*) from delivery_transfer_submit_guard") == [(1,)]
assert rows(
    con, "select count(*) from transfer_job where provider_receive_id='late-fixture-receipt'"
) == [(1,)]
assert len(converted["receipts"]) == 1 and len(converted["guards"]) == 1
print(
    "tasks",
    len(converted["tasks"]),
    "archived",
    len(converted["archive"]),
    "receipt",
    len(converted["receipts"]),
    "guard",
    len(converted["guards"]),
    "additional permits",
    0,
)

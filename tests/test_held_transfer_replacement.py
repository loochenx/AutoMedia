"""Receipts migrated without a caption can prove absence, never authorize a replay."""
from dataclasses import asdict
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.episode_identity import digest
from app.job_center.media_projection import MediaJobProjection
from app.routes.tasks import create_router
from app.services.episode_identity.cutover import prior_request
from app.services.episode_identity.submission import _request
from test_episode_source_replacement import ALTERNATE, mismatch as mismatch, versions


@pytest.fixture
def cutover(mismatch):
    r = mismatch
    r.engine.store.delivery_context_factory = r.engine._capture_delivery_context
    original = r.conn.execute("SELECT * FROM transfer_job WHERE id=?", (r.transfer["id"],)).fetchone()
    with r.conn:
        r.conn.execute("DELETE FROM episode_transfer_submission WHERE transfer_job_id=?", (original["id"],))
        r.conn.execute("INSERT INTO episode_cutover_request VALUES(?,?,?,'[]',?)", (
            original["id"], original["drive_id"], original["share_hash"], digest(asdict(_request(original))),
        ))
        r.conn.execute("INSERT INTO episode_cutover_owner VALUES(?,?,NULL)", (r.task["id"], original["id"]))
    return r


@pytest.fixture
def held(cutover):
    r = cutover
    old = json.loads(r.task["delivery_context_json"])
    old["root_binding_sha256"] = "a" * 64
    with r.conn:
        r.conn.execute("""UPDATE pipeline_task SET delivery_context_json=?, state='transferring',
            delivery_hold_reason='delivery_binding_changed',delivery_held_at=updated_at WHERE id=?""",
            (json.dumps(old), r.task["id"]))
    r.task = r.engine.store.get_task(r.task["id"])
    return r


def test_held_transfer_replaced_once_with_fresh_context_and_replay_guard(held):
    r = held
    api = FastAPI()
    api.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)))
    path = f"/tasks/{r.task['id']}"
    receipt = r.reservations.dump(r.original.id)
    detail = MediaJobProjection(r.conn, r.engine.store).detail(r.task["id"])
    assert detail["canReviewHeldTransfer"] and not detail["canRetry"]
    with pytest.raises(ValueError, match="核对原转存"):
        r.engine.retry_task(r.task["id"])
    changes = r.conn.total_changes
    with TestClient(api) as client:
        review = client.get(path + "/transfer-files").json()["recovery"]
        assert review["canReplaceSource"], review
        assert review["status"] == "blocked" and not review["suggestedFileId"]
        assert r.conn.total_changes == changes
        payload = {key: review[key] for key in ("taskVersion", "transferVersion")}
        assert client.post(path + "/confirm-file", json={**payload, "fileId": "earlier-episode"}).status_code == 409
        assert client.post(path + "/replace-source", json={**payload, "transferVersion": "stale"}).status_code == 409
        response = client.post(path + "/replace-source", json=payload)
        assert response.status_code == 202, response.text
        new = response.json()["id"]
        assert client.post(path + "/replace-source", json=payload).json()["id"] == new
    old = r.engine.store.get_task(r.task["id"])
    assert old["state"] == "cancelled" and old["delivery_context_json"] == r.task["delivery_context_json"]
    current = r.engine.store.get_task(new)
    assert current["state"] == "pending_search" and current["replaces_task_id"] == old["id"]
    assert r.engine._asset_delivery_context(current).output_episode == 2
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    assert r.reservations.dump(r.original.id) == receipt
    saved = r.conn.execute("SELECT * FROM transfer_job WHERE id=?", (r.transfer["id"],)).fetchone()
    assert prior_request(r.conn, saved, new)
    alternate = {**dict(saved), "url": ALTERNATE, "id": "new"}
    assert not prior_request(r.conn, alternate, new)
    with r.conn:
        r.conn.execute("DELETE FROM episode_identity_event WHERE kind='inherited_source_replaced'")
    assert prior_request(r.conn, alternate, new)
    r.drive.assert_not_called()


@pytest.mark.parametrize("case", ["binding", "account", "signature", "request", "truncated", "target", "unknown",
                                  "selection", "timeout", "inventory", "lease", "receipt", "disabled"])
def test_incomplete_held_transfer_evidence_never_allows_replacement(held, case, monkeypatch):
    r = held
    recovery = r.engine.transfer_recovery
    assert recovery.review(r.task["id"]).can_replace_source
    with r.conn:
        if case == "binding":
            r.conn.execute("UPDATE asset_root SET binding_version=binding_version+1")
        elif case in ("account", "signature"):
            key = "credentials_sha256" if case == "account" else "signing_key_sha256"
            r.conn.execute("UPDATE pipeline_task SET delivery_context_json=json_set(delivery_context_json,?,?) WHERE id=?",
                           ("$." + key, "b" * 64, r.task["id"]))
        elif case == "request":
            r.conn.execute("UPDATE episode_cutover_request SET request_sha256='invalid'")
        elif case == "truncated":
            r.conn.execute("UPDATE transfer_job SET submit_result_json=?", (json.dumps({"snapshotTruncated": True}),))
        elif case in ("target", "unknown"):
            name = "沧元图 S01E02.mkv" if case == "target" else "未知.mkv"
            item = {**r.transfer["discovered_files"][0], "name": name, "path": r.transfer["target_dir"] + "/" + name}
            r.conn.execute("UPDATE transfer_job SET discovered_files_json=?", (json.dumps([item]),))
        elif case == "selection":
            r.conn.execute("UPDATE episode_cutover_request SET files_json='[1]'")
        elif case == "timeout":
            r.conn.execute("UPDATE transfer_job SET receive_phase='timed_out'")
        elif case == "inventory":
            monkeypatch.setattr("app.application.transfer_recovery.replacement_target_present", lambda *_: True)
        elif case == "lease":
            r.conn.execute("UPDATE pipeline_task SET lease_until='2099-01-01T00:00:00Z'")
        elif case == "receipt":
            r.conn.execute("UPDATE pipeline_task SET cloud_file_id='selected'")
        else:
            r.conn.execute("UPDATE subscription SET enabled=0")
    assert not recovery.review(r.task["id"]).can_replace_source
    with pytest.raises(ValueError):
        recovery.replace_source(r.task["id"], **versions(r))
    assert r.engine.store.get_task(r.task["id"])["delivery_hold_reason"] == "delivery_binding_changed"
    assert not r.conn.execute("SELECT 1 FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()
    r.drive.assert_not_called()


def test_held_rollback_preserves_old_task_and_pause(held):
    r = held
    with r.conn:
        r.conn.execute("""CREATE TRIGGER reject_new BEFORE INSERT ON pipeline_task WHEN NEW.replaces_task_id IS NOT NULL
                       BEGIN SELECT RAISE(ABORT, 'rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="rejected"):
        r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    assert r.engine.store.get_task(r.task["id"]) == r.task


def test_historical_replacement_submits_only_one_new_source(held):
    import asyncio
    from unittest.mock import AsyncMock

    r = held
    task = r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    r.engine.resources.ingest("pansou", "沧元图 S01E02 1080p", ALTERNATE, source_key="alternate")
    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="staging"), list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "provider_state": "pending", "provider_receive_id": "new-provider-id", "target_cid": "staging",
        }),
    )
    r.drive.return_value = ({"id": r.request.drive_id}, client)
    for _ in range(2):
        asyncio.run(r.engine.process(r.engine.store.acquire_next()))
    current = r.engine.store.get_task(task["id"])
    assert current["state"] == "transferring" and not current["delivery_hold_reason"]
    assert current["transfer_job_id"] != r.transfer["id"]
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    client.offload.assert_awaited_once()
    assert client.offload.await_args.args[0] == ALTERNATE


@pytest.fixture
def inherited_failure(cutover):
    r = cutover
    with r.conn:
        r.conn.execute("UPDATE pipeline_task SET failure_code='file_identity_unconfirmed',retryable=0 WHERE id=?",
                       (r.task["id"],))
    r.task = r.engine.store.get_task(r.task["id"])
    return r


def test_unheld_inherited_absence_is_audited_without_replaying_original(inherited_failure):
    r = inherited_failure
    recovery = r.engine.transfer_recovery
    before = r.conn.total_changes
    review = recovery.review(r.task["id"])
    assert review.can_replace_source and review.reason_code == "held_transfer_missing"
    assert before == r.conn.total_changes
    child = recovery.replace_source(r.task["id"], **versions(r))
    assert recovery.replace_source(r.task["id"], **versions(r))["id"] == child["id"]
    assert r.engine.store.get_task(r.task["id"])["state"] == "cancelled"
    saved = r.conn.execute("SELECT * FROM transfer_job WHERE id=?", (r.transfer["id"],)).fetchone()
    assert prior_request(r.conn, saved, child["id"])
    assert not prior_request(r.conn, {**dict(saved), "url": ALTERNATE, "id": "new"}, child["id"])
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    r.drive.assert_not_called()


@pytest.mark.parametrize("case", ["inventory", "digest", "stage", "caption", "truncated"])
def test_failed_cutover_rechecks_evidence_on_submit(inherited_failure, case, monkeypatch):
    r = inherited_failure
    recovery = r.engine.transfer_recovery
    assert recovery.review(r.task["id"]).can_replace_source
    with r.conn:
        if case == "inventory":
            monkeypatch.setattr("app.application.transfer_recovery.replacement_target_present", lambda *_: True)
        elif case == "stage":
            r.conn.execute("UPDATE pipeline_task SET failure_stage='organize'")
        elif case == "caption":
            r.conn.execute("UPDATE episode_cutover_owner SET source_json='{}'")
        elif case == "truncated":
            r.conn.execute("UPDATE transfer_job SET submit_result_json=json_set(submit_result_json,'$.snapshotTruncated',1)")
        else:
            r.conn.execute("UPDATE episode_cutover_request SET request_sha256='changed'")
    assert not recovery.review(r.task["id"]).can_replace_source
    with pytest.raises(ValueError):
        recovery.replace_source(r.task["id"], **versions(r))
    assert not r.conn.execute("SELECT 1 FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()
    r.drive.assert_not_called()


@pytest.mark.parametrize("case", ["match", "wrong", "truncated", "multiple", "changed"])
def test_progress_share_checked_before_replacement_receive(inherited_failure, monkeypatch, case):
    import asyncio
    from unittest.mock import AsyncMock

    r = inherited_failure
    task = r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    url = "https://115cdn.com/s/current?password=1234"
    r.engine.resources.ingest("pansou", "沧元图 第一季【更2集】4K", url, source_key="current")
    monkeypatch.setattr(r.engine, "_pansou_check", AsyncMock(return_value={}))
    name = "沧元图.S01E01.mkv" if case == "wrong" else "沧元图.S01E02.mkv"
    files = [{"fileId": "88", "name": name, "parents": [], "size": 20000000}]
    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="staging"), list=AsyncMock(return_value=[]),
        walk_share=AsyncMock(return_value={"files": files * (2 if case == "multiple" else 1),
                                          "truncated": case == "truncated"}),
        share_root_file_ids=AsyncMock(return_value=["89" if case == "changed" else "88"]),
        offload=AsyncMock(return_value={"provider_state": "pending", "target_cid": "staging"}),
    )
    r.drive.return_value = ({"id": r.request.drive_id}, client)
    for _ in range(2):
        asyncio.run(r.engine.process(r.engine.store.acquire_next()))
    current = r.engine.store.get_task(task["id"])
    client.walk_share.assert_awaited_once()
    if case == "match":
        client.offload.assert_awaited_once()
        assert current["state"] == "transferring"
    else:
        client.offload.assert_not_awaited()
        assert current["state"] == "failed"
        if case != "changed":
            assert not current["delivery_reservation_id"] and not current["transfer_job_id"]


def test_migrated_caption_can_prove_wrong_target_without_unlocking_other_files(mismatch):
    r = mismatch
    r.engine.store.delivery_context_factory = r.engine._capture_delivery_context
    original = r.conn.execute("SELECT * FROM transfer_job WHERE id=?", (r.transfer["id"],)).fetchone()
    with r.conn:
        source = r.conn.execute("SELECT json_extract(proof_json,'$.claim') FROM episode_transfer_submission "
                                "WHERE transfer_job_id=?", (original["id"],)).fetchone()[0]
        r.conn.execute("DELETE FROM episode_transfer_submission WHERE transfer_job_id=?", (original["id"],))
        r.conn.execute("INSERT INTO episode_cutover_request VALUES(?,?,?,'[]',?)", (
            original["id"], original["drive_id"], original["share_hash"], digest(asdict(_request(original))),
        ))
        r.conn.execute("INSERT INTO episode_cutover_owner VALUES(?,?,?)", (r.task["id"], original["id"], source))
        r.conn.execute("UPDATE pipeline_task SET failure_code='file_target_conflict',retryable=0 WHERE id=?", (r.task["id"],))
    r.task = r.engine.store.get_task(r.task["id"])
    recovery = r.engine.transfer_recovery
    review = recovery.review(r.task["id"])
    assert review.can_replace_source and review.confirmable_file_ids == []
    with pytest.raises(ValueError, match="original_file_target_unconfirmed"):
        recovery._file_confirmation_state(r.task["id"], file_id="earlier-episode")
    child = recovery.replace_source(r.task["id"], **versions(r))
    assert child["replaces_task_id"] == r.task["id"]
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    r.drive.assert_not_called()


def test_inherited_provider_wait_does_not_change_original_request(cutover, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock
    r = cutover
    due = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
    key, transfer_id = r.task["id"], r.transfer["id"]
    with r.conn:
        r.conn.execute("UPDATE pipeline_task SET state='transferring',failure_code=NULL,delivery_hold_reason=NULL WHERE id=?", (key,))
        r.conn.execute("UPDATE transfer_job SET state='transferring',provider_receive_id='original',provider_target_cid='42',deadline_at=? WHERE id=?",
                       ((datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(), transfer_id))
    task = r.engine.store.get_task(key)
    evidence = r.engine.store.get_transfer(transfer_id)
    ctx = SimpleNamespace(drive_id=evidence["drive_id"], transfer_target_dir=evidence["target_dir"])
    stage = r.engine.transfer
    provider = SimpleNamespace(get_dir_id=AsyncMock(return_value="42"),
                               share_receive_status=AsyncMock(return_value={"found":True,"state":"pending",
                                   "providerReceiveId":"original","providerNextCheckAt":due}),
                               offload=AsyncMock())
    provider.offline_task_status = provider.share_receive_status
    from dataclasses import replace
    stage = type(stage)(replace(stage.dependencies, drive=lambda *_: ({"id": ctx.drive_id}, provider)))
    monkeypatch.setattr(stage, "_delivery_context", lambda *_:ctx)
    saved = r.conn.execute("SELECT * FROM episode_cutover_request WHERE transfer_id=?", (transfer_id,)).fetchone()
    observation = {**dict(saved), "authorized_at": evidence["submitted_at"], "source_json":None}
    asyncio.run(stage._confirm_inherited(task,evidence,observation))
    latest = r.engine.store.get_transfer(transfer_id)
    assert latest["provider_next_check_at"] == due
    assert latest["submit_result_json"] == evidence["submit_result_json"]
    assert latest["discovered_files_json"] == evidence["discovered_files_json"]
    assert r.engine.store.get_task(key)["next_run_at"] == due
    asyncio.run(stage._confirm_inherited(r.engine.store.get_task(key),latest,observation))
    provider.get_dir_id.assert_awaited_once()
    provider.share_receive_status.assert_awaited_once()
    provider.offload.assert_not_awaited()

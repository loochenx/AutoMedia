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
def held(mismatch):
    r = mismatch
    r.engine.store.delivery_context_factory = r.engine._capture_delivery_context
    original = r.conn.execute("SELECT * FROM transfer_job WHERE id=?", (r.transfer["id"],)).fetchone()
    old = json.loads(r.task["delivery_context_json"])
    old["root_binding_sha256"] = "a" * 64
    with r.conn:
        r.conn.execute("DELETE FROM episode_transfer_submission WHERE transfer_job_id=?", (original["id"],))
        r.conn.execute("INSERT INTO episode_cutover_request VALUES(?,?,?,'[]',?)", (
            original["id"], original["drive_id"], original["share_hash"], digest(asdict(_request(original))),
        ))
        r.conn.execute("INSERT INTO episode_cutover_owner VALUES(?,?,NULL)", (r.task["id"], original["id"]))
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

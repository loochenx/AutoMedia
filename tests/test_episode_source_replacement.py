import asyncio
from dataclasses import replace
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.application.delivery_reservation import DeliveryReservationService, DeliveryReservationError
from app.contracts.delivery_reservation import ReservationRequest
from app.domain import TaskState, resource_share_hash
from app.job_center.media_projection import MediaJobProjection
from app.routes.tasks import create_router
from current_pipeline import engine_for, movie_subscription, search_episode_pack


ORIGINAL = "magnet:?xt=urn:btih:" + "1" * 40
ALTERNATE = "magnet:?xt=urn:btih:" + "2" * 40


@pytest.fixture
def mismatch(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    sub = {
        **movie_subscription("replacement"), "title": "沧元图", "original_title": "沧元图",
        "kind": "tv", "category": "动漫", "season": 1,
    }
    engine.subscription_repo.add(sub)
    task, _ = engine.store.create_task(sub, 1, 2)
    search_episode_pack(engine, sub, [task], ORIGINAL, '沧元图 S01E02')
    provider = SimpleNamespace(ensure_dir_id=AsyncMock(return_value="staging"),list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={"provider_state":"pending","provider_receive_id":"original-receipt","target_cid":"staging"}))
    monkeypatch.setattr(engine, "_drive", lambda drive_id: ({"id":drive_id},provider))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    assert provider.offload.await_count == 1
    context = engine._asset_delivery_context(task)
    transfer = engine.store.find_or_create_transfer(
        task["id"], ORIGINAL, context.drive_id, context.transfer_target_dir,
    )
    old_file = {
        "id": "earlier-episode", "name": "沧元图.S01E01.mkv", "size": 200000000, "pickcode": "earlier",
        "path": f"{context.transfer_target_dir}/沧元图.S01E01.mkv",
    }
    transfer = engine.store.update_transfer(
        transfer["id"], state="completed", receive_phase="completed", discovered_files=[old_file],
    )
    reservations = DeliveryReservationService(conn)
    request = ReservationRequest(
        task_id=task["id"], root_id=context.root_id, binding_version=context.binding_version,
        drive_id=context.drive_id, media_kind="tv", tmdb_id=task["tmdb_id"], season=1, episode=2,
        source_sha256=transfer["share_hash"],
    )
    original = reservations.get(engine.store.get_task(task['id'])['delivery_reservation_id'])
    engine.transfer._sync_reservation_outcome(task['id'])
    task = engine.store.fail(
        task["id"], "transfer", "file_not_matched", "收到的是第 1 集", True, TaskState.PENDING_SEARCH,
    )
    drive = Mock()
    monkeypatch.setattr(engine, "_drive", drive)
    yield SimpleNamespace(
        conn=conn, engine=engine, sub=sub, task=task, transfer=transfer, original=original,
        reservations=reservations, drive=drive, request=request,
    )
    conn.close()


def versions(r):
    return {"task_version": r.task["updated_at"], "transfer_version": r.transfer["updated_at"]}


def test_http_replacement_keeps_receipt_and_retries_are_idempotent(mismatch):
    r = mismatch
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)), prefix="/api/v1")
    receipt = r.reservations.dump(r.original.id)
    path = f"/api/v1/tasks/{r.task['id']}"
    with TestClient(app) as client:
        review = client.get(path + "/transfer-files").json()["recovery"]
        assert review["status"] == "choose_file" and review["canReplaceSource"]
        payload = {key: review[key] for key in ("taskVersion", "transferVersion")}
        assert client.post(path + "/replace-source", json={**payload, "transferVersion": "stale"}).status_code == 409
        response = client.post(path + "/replace-source", json=payload)
        assert response.status_code == 202
        new_id = response.json()["id"]
        assert response.json()["jobId"] == f"media:{new_id}"
        assert client.post(path + "/replace-source", json=payload).json()["id"] == new_id
    task = r.engine.store.get_task(new_id)
    assert (task["season"], task["episode"], task["state"]) == (1, 2, "pending_search")
    assert task["replaces_task_id"] == r.task["id"]
    assert task["delivery_context_json"] == r.task["delivery_context_json"]
    link, = MediaJobProjection(r.conn, r.engine.store).detail(new_id)["relatedTasks"]
    assert link["id"] == f"media:{r.task['id']}" and link["relation"] == "original_transfer"
    previous = r.engine.store.get_task(r.task["id"])
    assert previous["state"] == "cancelled"
    assert previous["transfer_job_id"] == r.transfer["id"]
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    assert r.reservations.dump(r.original.id) == receipt
    r.drive.assert_not_called()


def test_replacement_excludes_original_source_and_has_independent_reservation(mismatch):
    r = mismatch
    stage = r.engine.transfer_recovery
    task = stage.replace_source(r.task["id"], **versions(r))
    repeated = ORIGINAL + "&tr=https%3A%2F%2Ftracker.example%2Fannounce"
    r.engine.resources.ingest("pansou", "沧元图 S01E02 1080p", repeated, source_key="same-magnet")
    assert r.engine.resource_refresh_eligibility(r.sub)["eligible"]
    asyncio.run(r.engine.search.run(task))
    task = r.engine.store.get_task(task["id"])
    assert task["state"] == "waiting_resource"
    with pytest.raises(ValueError, match="原转存"):
        r.engine.store.attach_manual_candidate(task["id"], repeated, "沧元图 S01E02")

    r.engine.resources.ingest("pansou", "沧元图 S01E02 1080p", ALTERNATE, source_key="different-magnet")
    r.engine.store.wake_waiting_resources(task["tmdb_id"], "tv", 1)
    asyncio.run(r.engine.search.run(r.engine.store.get_task(task["id"])))
    task = r.engine.store.get_task(task["id"])
    assert task["state"] == "pending_transfer"
    assert r.engine.store.selected_candidate(task["id"])["transfer_url"] == ALTERNATE
    request = replace(r.request, task_id=task["id"], source_sha256=resource_share_hash(ALTERNATE))
    with pytest.raises(DeliveryReservationError, match="reservation_replacement_identity_conflict"):
        r.reservations.reserve(request)
    decision = r.reservations.reserve(replace(request, version_intent=f"explicit:{r.task['id']}"))
    assert decision.action == "create_transfer"
    assert decision.reservation.id != r.original.id
    assert r.reservations.get(r.original.id).transfer_job_id == r.transfer["id"]


def test_worker_submits_only_alternate_source_and_uses_new_transfer(mismatch):
    r = mismatch
    task = r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    r.engine.resources.ingest("pansou", "沧元图 S01E02 1080p", ALTERNATE, source_key="alternate")
    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="staging"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "provider_state": "pending", "provider_receive_id": "new-provider-id", "target_cid": "staging",
        }),
    )
    r.drive.return_value = ({"id": r.request.drive_id}, client)
    for _ in range(2):
        asyncio.run(r.engine.process(r.engine.store.acquire_next()))
    current = r.engine.store.get_task(task["id"])
    assert current["state"] == "transferring"
    assert current["transfer_job_id"] != r.transfer["id"]
    assert r.reservations.get(current["delivery_reservation_id"]).version_intent == f"explicit:{r.task['id']}"
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    client.offload.assert_awaited_once()
    assert client.offload.await_args.args[0] == ALTERNATE


def test_replacement_creation_rolls_back_the_original_state_on_failure(mismatch):
    r = mismatch
    with r.conn:
        r.conn.execute("""CREATE TRIGGER reject_replacement BEFORE INSERT ON pipeline_task
                          WHEN NEW.replaces_task_id IS NOT NULL
                          BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture rollback"):
        r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    assert r.engine.store.get_task(r.task["id"]) == r.task


@pytest.mark.parametrize("case", ["timeout", "truncated", "existing_file", "stale_binding"])
def test_replacement_is_refused_when_previous_facts_are_incomplete(mismatch, case):
    r = mismatch
    if case == "timeout":
        r.task = r.engine.store.set_fields(r.task["id"], failure_code="transfer_timeout")
    elif case == "truncated":
        r.transfer = r.engine.store.update_transfer(r.transfer["id"], submit_result={"snapshotTruncated": True})
    elif case == "existing_file":
        r.task = r.engine.store.set_fields(r.task["id"], cloud_file_id="already-selected")
    else:
        with r.conn:
            r.conn.execute("UPDATE asset_root SET binding_version=binding_version+1")
    recovery = r.engine.transfer_recovery
    assert not recovery.review(r.task["id"]).can_replace_source
    with pytest.raises(ValueError):
        recovery.replace_source(r.task["id"], **versions(r))
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"
    assert r.conn.execute("SELECT COUNT(*) FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()[0] == 0
    r.drive.assert_not_called()

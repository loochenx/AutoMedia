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
from app.contracts.episode_identity import NativeCoordinate
from app.domain import TaskState, resource_share_hash
from app.job_center.media_projection import MediaJobProjection
from app.repositories import write_transaction
from app.routes.tasks import create_router
from app.services.episode_identity import EpisodeIdentityStore
from app.services.pan115 import CloudFile, OfflineTaskOutput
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
    with write_transaction(conn):
        EpisodeIdentityStore(conn).register_native(NativeCoordinate(sub["tmdb_id"], 1, 1))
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
        submit_result={**transfer["submit_result"], "snapshotTruncated": False},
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


def _prepare_truncated_download(r, file_name):
    r.task = r.engine.store.set_fields(r.task["id"], failure_code="file_identity_unconfirmed")
    transfer = r.engine.store.update_transfer(
        r.transfer["id"], submit_result={**r.transfer["submit_result"], "snapshotTruncated": True},
    )
    root = transfer["target_dir"]
    output = CloudFile("1001", "原下载产物", root + "/原下载产物", 0, True, parent_id="staging")
    video = CloudFile("1002", file_name, output.path + "/" + file_name, 100, False,
                      pickcode="original", parent_id=output.id)
    sibling = CloudFile("1003", "沧元图 S01E02.mkv", root + "/沧元图 S01E02.mkv", 100, False,
                        pickcode="unrelated", parent_id="staging")
    async def listing(path, directory_id, **kwargs):
        if path == root:
            assert directory_id == "staging"
            return [output, sibling]
        assert path == output.path
        assert directory_id == output.id
        return [video]
    client = SimpleNamespace(list_bound_directory=AsyncMock(side_effect=listing),
                             list=AsyncMock(return_value=[video]), offload=AsyncMock(),
                             offline_task_output=AsyncMock(return_value=OfflineTaskOutput(output.id, 100)))
    r.drive.return_value = ({"id": r.request.drive_id}, client)
    return transfer, client, video


@pytest.mark.parametrize(("status", "checks", "finished"), [
    ("pending", 2, False), ("pending", 3, True), ("failed", 1, True), ("unknown", 1, True),
])
def test_manifest_check_outcome_does_not_turn_missing_evidence_into_new_transfer(mismatch, status, checks, finished):
    from app.services.pan115 import OfflineTaskReviewError

    r = mismatch
    transfer, provider, _ = _prepare_truncated_download(r, "沧元图 S01E02.mkv")
    provider.offline_task_output.side_effect = OfflineTaskReviewError("原下载没有可核实的产物", status, "12")
    recovery = r.engine.transfer_recovery
    for _ in range(checks):
        with pytest.raises(ValueError, match="没有可核实"):
            asyncio.run(recovery.recheck_manifest(r.task["id"], task_version=r.task["updated_at"],
                                                 transfer_version=transfer["updated_at"]))
    review = recovery.review(r.task["id"])
    assert review.file_check_outcome
    assert review.file_check_outcome["attempts"] == checks
    assert review.file_check_outcome["finished"] is finished
    assert review.file_check_outcome["status"] == status
    assert not review.can_replace_source and not review.confirmed_packs
    provider.offload.assert_not_called()
    provider.list_bound_directory.assert_not_called()


@pytest.mark.parametrize(("file_name", "expected"), [
    ("沧元图 S01E02.mkv", "resume"),
    ("沧元图 S01E01.mkv", "replace"),
    ("未编号视频.mkv", "review"),
])
def test_recheck_original_download_publishes_only_its_output_and_preserves_episode_guards(mismatch, file_name, expected):
    r = mismatch
    transfer, provider, video = _prepare_truncated_download(r, file_name)
    related, _ = r.engine.store.create_task(r.sub, 1, 1)
    r.engine.store.set_fields(related["id"], state="pending_transfer")
    attached = r.engine.store.find_or_create_transfer(
        related["id"], ORIGINAL, transfer["drive_id"], transfer["target_dir"],
    )
    assert attached["id"] == transfer["id"]
    decision = r.reservations.reserve(replace(r.request, task_id=related["id"], episode=1))
    r.reservations.bind_transfer(decision.reservation.id, related["id"], transfer["id"])
    r.engine.store.fail(related["id"], "transfer", "file_identity_unconfirmed", "原文件待核对", False, TaskState.PENDING_SEARCH)
    old_task = r.engine.store.get_task(r.task["id"])
    permit, = r.conn.execute("SELECT * FROM delivery_transfer_submit_guard").fetchall()
    original_reservation = r.reservations.dump(r.original.id)
    path = f"/tasks/{r.task['id']}"
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)))
    with TestClient(app) as client:
        partial = client.get(path + "/transfer-files").json()
        before = partial["recovery"]
        assert before["canRecheckFiles"] and not before["canReplaceSource"]
        assert not partial["files"]
        provider.offline_task_output.assert_not_called()
        payload = {key: before[key] for key in ("taskVersion", "transferVersion")}
        assert client.post(path + "/confirm-file", json={**payload, "fileId": "earlier-episode"}).status_code == 409
        provider.list.assert_not_called()
        assert client.post(path + "/recheck-transfer-files", json={**payload, "taskVersion": "stale"}).status_code == 409
        provider.offline_task_output.assert_not_called()
        response = client.post(path + "/recheck-transfer-files", json=payload)
        assert response.status_code == 204, response.text
        assert provider.offline_task_output.await_count == 2
        assert provider.list_bound_directory.await_count == 4
        assert client.post(path + "/recheck-transfer-files", json=payload).status_code == 204
        assert provider.list_bound_directory.await_count == 4
        page = client.get(path + "/transfer-files").json()
        review = page["recovery"]
        assert [file["fileId"] for file in page["files"]] == [video.id]
        assert review["transferVersion"] != before["transferVersion"]
        assert not review["canRecheckFiles"]
        related_page = client.get(f"/tasks/{related['id']}/transfer-files").json()
        assert related_page["recovery"]["transferVersion"] == review["transferVersion"]
        assert related_page["files"] == page["files"]
        assert provider.list_bound_directory.await_count == 4
        assert r.engine.store.get_task(r.task["id"]) == old_task
        assert r.reservations.dump(r.original.id) == original_reservation
        assert list(r.conn.execute("SELECT * FROM delivery_transfer_submit_guard")) == [permit]
        updated = r.engine.store.get_transfer(transfer["id"])
        assert updated["submit_result"]["fileRecheck"]["previousFiles"] == transfer["discovered_files"]
        assert updated["submit_result"]["snapshotTruncated"] is False
        fresh = {key: review[key] for key in ("taskVersion", "transferVersion")}
        if expected == "resume":
            assert review["suggestedFileId"] == video.id and not review["canReplaceSource"]
            assert client.post(path + "/confirm-file", json={**payload, "fileId": video.id}).status_code == 409
            response = client.post(path + "/confirm-file", json={**fresh, "fileId": video.id})
            assert response.status_code == 200 and response.json()["state"] == "pending_organize", response.text
        elif expected == "replace":
            assert review["canReplaceSource"]
            assert client.post(path + "/replace-source", json=fresh).status_code == 202
        else:
            assert not review["canReplaceSource"]
            assert client.post(path + "/replace-source", json=fresh).status_code == 409
    provider.offload.assert_not_called()


@pytest.mark.parametrize("failure", ["incomplete", "changed", "lost_scope"])
def test_recheck_does_not_publish_mixed_or_incomplete_manifests(mismatch, failure):
    r = mismatch
    transfer, provider, video = _prepare_truncated_download(r, "沧元图 S01E02.mkv")
    if failure == "incomplete":
        provider.offline_task_output.return_value = OfflineTaskOutput("1001", 200)
    else:
        listing = provider.list_bound_directory.side_effect
        async def change(path, directory_id, **kwargs):
            rows = await listing(path, directory_id, **kwargs)
            if path != transfer["target_dir"] and provider.list_bound_directory.await_count == 4:
                if failure == "changed":
                    return [CloudFile("999", video.name, video.path, 100, False,
                                      pickcode="changed", parent_id=video.parent_id)]
                r.engine.store.set_fields(r.task["id"], episode_hold_reason="scheduled")
            return rows
        provider.list_bound_directory.side_effect = change
    with pytest.raises(ValueError, match="不一致|已变化"):
        asyncio.run(r.engine.transfer_recovery.recheck_manifest(
            r.task["id"], task_version=r.task["updated_at"], transfer_version=transfer["updated_at"],
        ))
    assert r.engine.store.get_transfer(transfer["id"]) == transfer
    provider.offload.assert_not_called()
    assert not r.conn.in_transaction


def test_http_replacement_keeps_receipt_and_retries_are_idempotent(mismatch):
    r = mismatch
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)), prefix="/api/v1")
    receipt = r.reservations.dump(r.original.id)
    path = f"/api/v1/tasks/{r.task['id']}"
    with TestClient(app) as client:
        review = client.get(path + "/transfer-files").json()["recovery"]
        assert review["status"] == "blocked" and review["canReplaceSource"]
        assert review["confirmableFileIds"] == [] and review["reasonCode"] == "no_matching_file"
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


def test_replacement_revalidates_episode_identity_after_review(mismatch):
    r = mismatch
    recovery = r.engine.transfer_recovery
    assert recovery.review(r.task["id"]).can_replace_source
    receipt = r.reservations.dump(r.original.id)
    with r.conn:
        r.conn.execute(
            "UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=? AND season=1 AND episode=1",
            (r.task["tmdb_id"],),
        )
    with pytest.raises(ValueError, match="整包文件清单"):
        recovery.replace_source(r.task["id"], **versions(r))
    assert not recovery.review(r.task["id"]).can_replace_source
    assert r.engine.store.get_task(r.task["id"]) == r.task
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    assert r.reservations.dump(r.original.id) == receipt
    r.drive.assert_not_called()


@pytest.mark.parametrize("case", [
    "timeout", "truncated", "unknown_completeness", "empty", "unresolved_video", "multiple_matches",
    "existing_file", "stale_binding",
])
def test_replacement_is_refused_when_previous_facts_are_incomplete(mismatch, case):
    r = mismatch
    if case == "timeout":
        r.task = r.engine.store.set_fields(r.task["id"], failure_code="transfer_timeout")
    elif case in ("truncated", "unknown_completeness"):
        result = dict(r.transfer["submit_result"])
        if case == "truncated":
            result["snapshotTruncated"] = True
        else:
            del result["snapshotTruncated"]
        r.transfer = r.engine.store.update_transfer(r.transfer["id"], submit_result=result)
    elif case in ("empty", "unresolved_video", "multiple_matches"):
        files = list(r.transfer["discovered_files"])
        if case == "empty":
            files.clear()
        else:
            names = ["未编号.mkv"] if case == "unresolved_video" else ["沧元图.S01E02.mkv", "沧元图.S01E02.mp4"]
            files.extend({
                "id": name, "name": name, "path": f"{r.transfer['target_dir']}/{name}",
                "size": 200000000, "pickcode": name,
            } for name in names)
        r.transfer = r.engine.store.update_transfer(r.transfer["id"], discovered_files=files)
        r.task = r.engine.store.set_fields(r.task["id"], failure_code="file_identity_unconfirmed")
    elif case == "existing_file":
        r.task = r.engine.store.set_fields(r.task["id"], cloud_file_id="already-selected")
    else:
        with r.conn:
            r.conn.execute("UPDATE asset_root SET binding_version=binding_version+1")
    recovery = r.engine.transfer_recovery
    receipt = r.reservations.dump(r.original.id)
    assert not recovery.review(r.task["id"]).can_replace_source
    with pytest.raises(ValueError):
        recovery.replace_source(r.task["id"], **versions(r))
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"
    assert r.engine.store.get_transfer(r.transfer["id"]) == r.transfer
    assert r.reservations.dump(r.original.id) == receipt
    assert r.conn.execute("SELECT COUNT(*) FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()[0] == 0
    r.drive.assert_not_called()


def test_gap_page_recommends_only_new_verified_sources_without_mutating_task(mismatch):
    from app.services.episode_gap_query import gap_page

    r = mismatch
    for i, url in enumerate([ORIGINAL + "&tr=ignored", ALTERNATE, ALTERNATE + "&tr=ignored"]):
        r.engine.resources.ingest("pansou", "沧元图 S01E02 1080p", url, source_key=f"source-{i}")
    r.engine.search.eligible_candidates(r.task, r.sub, classify=True)
    before = r.conn.total_changes
    page = gap_page(r.conn, r.engine.snapshots, limit=30, offset=0, group="review", pipeline=r.engine)
    item, = page["items"]
    assert not item["canSearch"] and "确认缺少" in item["reason"]
    assert [a["source"] for a in item["alternatives"]] == ["pansou"]
    assert "magnet:" not in str(page)
    assert page["outcomes"] == [
        {"source": provider, "name": None, "indexed": 1, "delivered": 0}
        for provider in ("pansou", "telegram")
    ]
    assert r.conn.total_changes == before
    assert not r.conn.in_transaction
    r.drive.assert_not_called()


@pytest.mark.parametrize("file_name,should_search", [
    ("沧元图 S01E01.mkv", True), ("沧元图 S01E02.mkv", False), ("未知视频.mkv", False),
])
def test_scheduled_manifest_review_only_discovers_proven_gaps(mismatch, monkeypatch, file_name, should_search):
    from app.job_center import JobCenter
    from app.job_center.gap_jobs import GapJobs
    from app.services.episode_gap_query import gap_page

    r = mismatch
    transfer, provider, video = _prepare_truncated_download(r, file_name)
    center = JobCenter(r.conn, r.engine, SimpleNamespace())
    discover = AsyncMock(return_value=[])
    monkeypatch.setattr(GapJobs, "discover", discover)
    r.engine.config.resourcePrewarmScope = "disabled"
    center.gap_jobs.enqueue_due()
    assert center.store.acquire() is None
    r.engine.config.resourcePrewarmScope = "missing"
    center.gap_jobs.enqueue_due()
    center.gap_jobs.enqueue_due()
    job = center.store.acquire()
    assert job["kind"] == "episode_gap_review"
    page = gap_page(r.conn, r.engine.snapshots, limit=30, offset=0, group="processing", pipeline=r.engine)
    assert "不完整" in page["items"][0]["reason"]
    assert page["items"][0]["episodeWork"]["state"] == "running"
    assert page["items"][0]["requiresDecision"] is False
    provider.offline_task_output.assert_not_called()
    asyncio.run(center._execute(job))
    center.store.finish(job["id"], "succeeded", "完成")
    center.gap_jobs.enqueue_due()
    assert center.store.acquire() is None
    assert provider.offline_task_output.await_count == 2
    assert discover.await_count == int(should_search)
    assert r.engine.store.get_transfer(transfer["id"])["discovered_files"][0]["id"] == video.id
    assert r.engine.store.get_task(r.task["id"])["state"] == "failed"
    assert r.conn.execute("SELECT count(*) FROM pipeline_task").fetchone()[0] == 1
    provider.offload.assert_not_called()


def test_scheduled_review_skips_paused_subscription_after_enqueue(mismatch):
    from app.job_center import JobCenter

    r = mismatch
    _prepare_truncated_download(r, "沧元图 S01E01.mkv")
    center = JobCenter(r.conn, r.engine, SimpleNamespace())
    r.engine.config.resourcePrewarmScope = "missing"
    center.gap_jobs.enqueue_due()
    job = center.store.acquire()
    with r.conn:
        r.conn.execute("UPDATE subscription SET enabled=0 WHERE id=?", (r.sub["id"],))
    asyncio.run(center._execute(job))
    r.drive.assert_not_called()
    assert r.engine.store.get_task(r.task["id"]) == r.task


@pytest.mark.parametrize("headline", ["沧元图 S01E02 1080p", "沧元图 第一季 更新至第2集 1080p"])
def test_replacement_prefers_stated_episode_over_inferred_update_range(mismatch, headline):
    r = mismatch
    task = r.engine.transfer_recovery.replace_source(r.task["id"], **versions(r))
    later = "https://115cdn.com/s/later?password=1234"
    exact = "https://115cdn.com/s/exact?password=1234"
    r.engine.resources.ingest("pansou", "沧元图 第一季【更3集】4K", later, source_key="later")
    r.engine.resources.ingest("pansou", headline, exact, source_key="exact")
    asyncio.run(r.engine.search.run(task))
    candidates = r.engine.store.candidates(task["id"])
    assert len(candidates) == 2
    assert candidates[0]["selected"] and candidates[0]["high_confidence"]
    assert candidates[0]["share_hash"] == resource_share_hash(exact)
    assert not candidates[1]["high_confidence"]
    assert not candidates[1]["auto_excluded"]
    r.drive.assert_not_called()


@pytest.mark.parametrize("caption", [
    "沧元图 S01E02 更新至3集",
    "沧元图 第1-3集 更新至3集",
    "沧元图 更新至3集 全3集",
    "沧元图 更新至3集 灵笼 更4集",
    "沧元图 https://example.org/更3集",
])
def test_explicit_packs_and_mixed_captions_are_not_progress_only(caption):
    from app.services.resource_parsing import progress_only_episode

    assert progress_only_episode(caption) is None


@pytest.mark.parametrize("mode,expected", [
    ("absent", "excludes_episode"), ("incomplete", "incomplete_manifest"),
    ("unknown", None), ("stale_claim", None), ("over_budget", None), ("wrong_identity", None),
    ("withdrawn", None), ("withdrawn_incomplete", None), ("wrong_task_episode", None), ("root_rebound", None),
])
def test_inbox_file_evidence_is_scoped_and_read_only(mismatch, mode, expected, monkeypatch):
    from app.job_center.decision_inbox import decision_page
    from app.job_center import file_review_evidence as projection

    r = mismatch
    if mode in {"incomplete", "withdrawn_incomplete", "unknown"}:
        r.engine.store.set_fields(r.task["id"], failure_code="file_identity_unconfirmed")
        r.engine.store.update_transfer(r.transfer["id"], submit_result={"snapshotTruncated": True} if mode != "unknown" else {})
    if mode.startswith("withdrawn"):
        with r.conn:
            r.conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=? AND season=? AND episode=?",
                           (r.task["tmdb_id"], r.task["season"], r.task["episode"]))
        assert r.engine.transfer_recovery.review(r.task["id"]).reason_code == "delivery_episode_mapping_changed"
    if mode == "wrong_task_episode":
        with r.conn:
            r.conn.execute("UPDATE pipeline_task SET episode=3 WHERE id=?", (r.task["id"],))
    if mode == "root_rebound":
        with r.conn:
            r.conn.execute("UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?", (r.original.root_id,))
    if mode == "over_budget":
        monkeypatch.setattr(projection, "MAX_FILES", 0)
    if mode == "stale_claim":
        with r.conn:
            r.conn.execute("UPDATE delivery_reservation_claim SET state='cancelled' WHERE task_id=?", (r.task["id"],))
    if mode == "wrong_identity":
        # Current projection no longer proves all videos belong to other episodes.
        files = r.transfer["discovered_files"]
        files[0] = {**files[0], "name": "未标注的视频.mkv", "path": r.transfer["target_dir"] + "/未标注的视频.mkv"}
        r.engine.store.update_transfer(r.transfer["id"], discovered_files=files)
    before = r.conn.total_changes
    for decision in (None, "media:" + r.task["id"]):
        result = decision_page(r.conn, r.original.root_id, "all", 40, None, decision_id=decision)
        item, = [i for i in result["items"] if i["ownerId"] == r.task["id"]]
        assert item.get("fileEvidence") == expected
    assert before == r.conn.total_changes
    r.drive.assert_not_called()

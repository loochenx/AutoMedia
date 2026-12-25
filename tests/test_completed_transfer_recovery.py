"""Recovery reuses a proven receive, never submits a replacement to 115."""

import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.delivery_reservation import DeliveryReservationService
from app.application.transfer_recovery import verify_recovered_source
from app.contracts.delivery_reservation import ReservationRequest
from app.domain import TaskState
from app.pipeline_store import iso, utcnow
from app.services.pan115 import CloudFile
from app.routes.tasks import create_router
from current_pipeline import engine_for, movie_subscription


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription('recovery')
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.set_fields(task['id'], state='pending_transfer')
    context = engine._asset_delivery_context(task)
    transfer = engine.store.find_or_create_transfer(
        task['id'], 'https://115.com/s/recovery', context.drive_id, context.transfer_target_dir,
    )
    source = {'id': 'source', 'name': '测试电影.mkv', 'path': context.transfer_target_dir + '/测试电影.mkv',
              'size': 1000, 'pickcode': 'source-pickcode'}
    transfer = engine.store.update_transfer(transfer['id'], state='completed', receive_phase='completed',
                                            discovered_files=[source])
    reservations = DeliveryReservationService(conn)
    decision = reservations.reserve(ReservationRequest(
        task_id=task['id'], root_id=context.root_id, binding_version=context.binding_version,
        drive_id=context.drive_id, media_kind='movie', tmdb_id=task['tmdb_id'], season=None, episode=None,
        source_sha256=transfer['share_hash'],
    ))
    reservations.bind_transfer(decision.reservation.id, task['id'], transfer['id'])
    engine.store.fail(task['id'], 'transfer', 'file_not_matched', '旧匹配器未找到文件', True, TaskState.PENDING_SEARCH)
    client = SimpleNamespace(list=AsyncMock(return_value=[CloudFile(**source, is_directory=False)]))
    monkeypatch.setattr(engine, '_drive', lambda identifier: ({'id': identifier}, client))
    yield SimpleNamespace(conn=conn, engine=engine, task=engine.store.get_task(task['id']),
                          transfer=transfer, context=context, source=source, client=client,
                          reservations=reservations)
    conn.close()


def confirm(r, **versions):
    review = r.engine.transfer_recovery.review(r.task['id'])
    values = {'task_version': review.task_version, 'transfer_version': review.transfer_version, **versions}
    return asyncio.run(r.engine.transfer_recovery.confirm(r.task['id'], r.source['id'], **values))


def test_read_only_review_and_verified_resume_preserve_transfer_and_reservation(recovery):
    r = recovery
    before = r.engine.store.get_transfer(r.transfer['id'])
    reservation = r.reservations.dump(r.task['delivery_reservation_id'])
    review = r.engine.transfer_recovery.review(r.task['id'])
    assert review.status == 'ready' and review.suggested_file_id == r.source['id']
    r.client.list.assert_not_called()
    task = confirm(r)
    assert task['state'] == 'pending_organize'
    assert task['cloud_file_id'] == r.source['id'] and task['cloud_path'] == r.source['path']
    assert task['failure_code'] is None and not task['retryable']
    r.client.list.assert_awaited_once_with(r.context.transfer_target_dir, strict=True, fresh=True, max_items=20001)
    assert r.engine.store.get_transfer(r.transfer['id']) == before
    assert r.reservations.dump(r.task['delivery_reservation_id']) == reservation
    proof = r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchone()
    assert json.loads(proof['source_json']) == r.source
    events = r.engine.store.events(task['id'])
    # A repeated request acknowledges the same action, without enqueueing it twice.
    result = asyncio.run(r.engine.transfer_recovery.confirm(task['id'], r.source['id'],
                         task_version=review.task_version, transfer_version=review.transfer_version))
    assert result['state'] == 'pending_organize'
    assert r.engine.store.events(task['id']) == events
    assert r.client.list.await_count == 1


def test_file_review_groups_only_current_claims_of_the_completed_transfer(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    base = {**movie_subscription("whole"), "kind": "tv", "tmdb_id": 8001, "title": "分集核对"}
    series = {**base, "season": None}
    season = {**base, "id": "season", "season": 1}
    engine.subscription_repo.add(series)
    engine.subscription_repo.add(season)
    provider = AsyncMock(side_effect=AssertionError("group review must use SQLite only"))
    monkeypatch.setattr(engine, "_drive", provider)
    reservations = DeliveryReservationService(conn)

    def failed_task(subscription, episode, transfer):
        task, _ = engine.store.create_task(subscription, 1, episode)
        task = engine.store.set_fields(task["id"], state="pending_transfer")
        context = engine._asset_delivery_context(task)
        if transfer is None:
            transfer = engine.store.find_or_create_transfer(
                task["id"], f"https://115.com/s/group{episode}", context.drive_id, context.transfer_target_dir,
            )
            transfer = engine.store.update_transfer(transfer["id"], state="completed", receive_phase="completed")
        else:
            reused = engine.store.find_or_create_transfer(
                task["id"], transfer["url"], context.drive_id, context.transfer_target_dir,
            )
            assert reused["id"] == transfer["id"]
        decision = reservations.reserve(ReservationRequest(
            task["id"], context.root_id, context.binding_version, context.drive_id,
            "tv", task["tmdb_id"], 1, episode, transfer["share_hash"],
        ))
        reservations.bind_transfer(decision.reservation.id, task["id"], transfer["id"])
        engine.store.fail(
            task["id"], "transfer", "file_identity_unconfirmed", "原文件待核对", False, TaskState.PENDING_SEARCH,
        )
        return task["id"], transfer

    first, transfer = failed_task(series, 1, None)
    second, _ = failed_task(season, 2, transfer)
    hidden, _ = failed_task(season, 3, transfer)
    held, _ = failed_task(season, 4, transfer)
    cancelled_claim, _ = failed_task(season, 5, transfer)
    other, _ = failed_task(season, 6, None)
    engine.store.set_fields(hidden, history_hidden_at=iso())
    engine.store.set_fields(held, delivery_hold_reason="delivery_binding_changed")
    with conn:
        conn.execute("UPDATE delivery_reservation_claim SET state='cancelled' WHERE task_id=?", (cancelled_claim,))
    before = conn.total_changes
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
    with TestClient(app) as client:
        response = client.get(f"/tasks/{first}/transfer-files")
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["recovery"]["transferId"] == transfer["id"]
        assert page["relatedFileTasks"] == [
            {"taskId": first, "subscriptionId": "whole", "title": "分集核对", "season": 1, "episode": 1},
            {"taskId": second, "subscriptionId": "season", "title": "分集核对", "season": 1, "episode": 2},
        ]
        assert [item["taskId"] for item in client.get(f"/tasks/{other}/transfer-files").json()["relatedFileTasks"]] == [other]
        assert conn.total_changes == before
        assert not conn.in_transaction
        provider.assert_not_called()

        with conn:
            conn.execute("UPDATE subscription SET enabled=0 WHERE id='season'")
        assert [item["taskId"] for item in client.get(f"/tasks/{first}/transfer-files").json()["relatedFileTasks"]] == [first]
        engine.store.update_transfer(transfer["id"], state="transferring")
        assert "relatedFileTasks" not in client.get(f"/tasks/{first}/transfer-files").json()
    conn.close()


@pytest.mark.parametrize('change', ['missing', 'size', 'pickcode', 'path'])
def test_missing_or_changed_remote_source_cannot_resume(recovery, change):
    r = recovery
    if change == 'missing':
        r.client.list.return_value = []
    else:
        source = {**r.source, change: 999 if change == 'size' else 'changed'}
        r.client.list.return_value = [CloudFile(**source, is_directory=False)]
    with pytest.raises(ValueError, match='原文件'):
        confirm(r)
    assert r.engine.store.get_task(r.task['id']) == r.task
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()


@pytest.mark.parametrize('version', ['task_version', 'transfer_version'])
def test_stale_request_is_rejected_before_any_provider_call(recovery, version):
    with pytest.raises(ValueError, match='已变化'):
        confirm(recovery, **{version: 'old'})
    recovery.client.list.assert_not_called()


@pytest.mark.parametrize('change', ['task', 'transfer', 'root', 'reservation', 'claim'])
def test_changes_during_read_are_not_overwritten(recovery, change):
    r = recovery
    async def listing(*args, **kwargs):
        if change == 'task':
            r.engine.store.set_fields(r.task['id'], state='cancelled')
        elif change == 'transfer':
            r.engine.store.update_transfer(r.transfer['id'], failure_code='changed')
        else:
            with r.conn:
                if change == 'root':
                    r.conn.execute('UPDATE asset_root SET binding_version=binding_version+1 WHERE id=?', (r.context.root_id,))
                elif change == 'reservation':
                    r.conn.execute('UPDATE delivery_reservation SET attempt_generation=attempt_generation+1 WHERE id=?', (r.task['delivery_reservation_id'],))
                else:
                    r.conn.execute("UPDATE delivery_reservation_claim SET state='cancelled' WHERE task_id=?", (r.task['id'],))
        return [CloudFile(**r.source, is_directory=False)]
    r.client.list.side_effect = listing
    with pytest.raises(ValueError):
        confirm(r)
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()
    assert r.engine.store.get_task(r.task['id'])['state'] == ('cancelled' if change == 'task' else 'failed')


@pytest.mark.parametrize('block', ['held', 'leased', 'paused', 'unfinished', 'uncertain', 'maintenance'])
def test_unsafe_states_are_rejected_before_provider_access(recovery, block):
    r = recovery
    if block == 'held':
        r.engine.store.set_fields(r.task['id'], delivery_hold_reason='delivery_maintenance_hold')
    elif block == 'leased':
        r.engine.store.set_fields(r.task['id'], lease_until=iso(utcnow()+timedelta(minutes=5)))
    elif block == 'paused':
        with r.conn:
            r.conn.execute('UPDATE subscription SET enabled=0 WHERE id=?', (r.task['subscription_id'],))
    elif block == 'unfinished':
        r.engine.store.update_transfer(r.transfer['id'], state='transferring')
    elif block == 'uncertain':
        r.engine.store.set_fields(r.task['id'], failure_code='transfer_timeout')
    else:
        r.engine.delivery_maintenance_hold = True
    assert r.engine.transfer_recovery.review(r.task['id']).status in {'blocked', 'reconcile'}
    with pytest.raises(ValueError):
        confirm(r)
    r.client.list.assert_not_called()


def test_recovery_record_and_transition_roll_back_together(recovery):
    r = recovery
    with r.conn:
        r.conn.execute("""CREATE TRIGGER reject_recovery_event BEFORE INSERT ON pipeline_event
                          BEGIN SELECT RAISE(ABORT, 'injected'); END""")
    with pytest.raises(Exception, match='injected'):
        confirm(r)
    assert r.engine.store.get_task(r.task['id']) == r.task
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()


def test_source_is_revalidated_before_organizer_writes(recovery):
    r = recovery
    task = confirm(r)
    r.client.list.return_value = []
    with pytest.raises(ValueError, match='原文件'):
        asyncio.run(verify_recovered_source(r.conn, task, r.client))
    assert r.engine.store.get_task(task['id'])['state'] == 'pending_organize'


def test_choose_source_and_timeout_have_actionable_review(recovery):
    r = recovery
    r.engine.store.set_fields(r.task['id'], failure_code='season_unknown')
    assert r.engine.transfer_recovery.review(r.task['id']).status == 'choose_source'
    r.engine.store.set_fields(r.task['id'], failure_code='transfer_timeout')
    assert r.engine.transfer_recovery.review(r.task['id']).status == 'reconcile'
    r.client.list.assert_not_called()


def test_cancellation_during_provider_read_leaves_no_recovery_record(recovery):
    r = recovery
    r.client.list.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        confirm(r)
    assert r.engine.store.get_task(r.task['id']) == r.task
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()


@pytest.mark.parametrize('kind', ['foreign_file', 'sidecar', 'duplicate_id', 'healthy_task'])
def test_manual_choice_cannot_bypass_original_manifest_and_failure_boundary(recovery, kind):
    r = recovery
    source = r.source
    file_id = source['id']
    if kind == 'foreign_file':
        file_id = 'another-receive'
    elif kind == 'sidecar':
        source = {**source, 'name': '说明.txt', 'path': r.context.transfer_target_dir+'/说明.txt'}
        r.engine.store.update_transfer(r.transfer['id'], discovered_files=[source])
    elif kind == 'duplicate_id':
        r.engine.store.update_transfer(r.transfer['id'], discovered_files=[source, source])
    else:
        r.engine.store.set_fields(r.task['id'], state='pending_transfer')
    with pytest.raises(ValueError):
        asyncio.run(r.engine.transfer_recovery.confirm(r.task['id'], file_id))
    r.client.list.assert_not_called()
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()


def test_offline_audit_does_not_mutate_or_contact_provider(recovery):
    from tools.task_recovery_audit import audit
    r = recovery
    before = r.conn.total_changes
    report = audit(r.conn)
    assert report['readOnly'] and report['providerRequests'] == 0
    assert report['counts'] == {'verify_source_then_resume': 1}
    assert report['items'][0]['matchedFile']['id'] == r.source['id']
    assert r.conn.total_changes == before
    r.client.list.assert_not_called()


def test_timeout_directory_check_does_not_settle_provider_submission(recovery):
    r = recovery
    r.engine.store.update_transfer(r.transfer['id'], state='failed', receive_phase='timed_out')
    r.engine.store.set_fields(r.task['id'], failure_code='transfer_timeout')
    before = r.conn.total_changes
    report = asyncio.run(r.engine.transfer_recovery.inspect_remote(r.task['id']))
    assert report.status == 'unconfirmed' and report.matched_file_id == r.source['id']
    assert not report.provider_submission_confirmed
    assert r.conn.total_changes == before
    assert r.engine.store.get_task(r.task['id'])['state'] == 'failed'
    assert r.engine.store.get_transfer(r.transfer['id'])['receive_phase'] == 'timed_out'


def test_remote_check_stops_before_expanding_large_tree(recovery):
    r = recovery
    r.client.list.return_value = [CloudFile(str(i), str(i), r.context.transfer_target_dir+'/'+str(i), 0, True) for i in range(40)]
    report = asyncio.run(r.engine.transfer_recovery.inspect_remote(r.task['id']))
    assert report.status == 'incomplete' and report.truncated
    assert r.client.list.await_count == 1
    assert not r.conn.execute('SELECT * FROM completed_transfer_recovery').fetchall()


def test_directory_bound_stops_provider_pagination(recovery, monkeypatch):
    from app.services.pan115 import Pan115Client
    client = Pan115Client('bounded-recovery', 'fixture', {})
    monkeypatch.setattr(client, 'get_dir_id', AsyncMock(return_value='root'))
    offsets = []
    class Response:
        def __init__(self, start): self.start = start
        def json(self):
            return {'state': True, 'count': 5000, 'data': [
                {'fid': str(i), 'n': f'{i}.mkv', 's': 1, 'pc': str(i)}
                for i in range(self.start, self.start+1000)
            ]}
    async def request(*args, **kwargs):
        start = int(kwargs['params']['offset']);offsets.append(start)
        return Response(start)
    monkeypatch.setattr(client, '_request', request)
    items = asyncio.run(client.list('/source', strict=True, max_items=1001))
    assert len(items) == 1001 and offsets == [0, 1000]


def test_remote_check_counts_directories_in_enumeration_budget(recovery):
    r = recovery
    root = r.context.transfer_target_dir
    directory = CloudFile('dir', 'dir', root+'/dir', 0, True)
    video = CloudFile('video', 'video.mkv', root+'/video.mkv', 1, False, 'pc')
    r.client.list.return_value = [directory] + [video] * 20000
    report = asyncio.run(r.engine.transfer_recovery.inspect_remote(r.task['id']))
    assert report.status == 'incomplete' and report.truncated
    assert report.file_count == 19999 and r.client.list.await_count == 1


def test_http_contract_versions_and_old_client_payload(recovery):
    r = recovery
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=r.engine)), prefix='/api/v1')
    with TestClient(app) as client:
        path = f'/api/v1/tasks/{r.task["id"]}'
        review = client.get(path + '/transfer-files')
        assert review.status_code == 200
        data = review.json()
        assert data['recovery']['status'] == 'ready'
        assert data['recovery']['suggestedFileId'] == r.source['id']
        assert data['recovery']['taskVersion'] == r.task['updated_at']
        denied = client.post(path + '/confirm-file', json={'fileId': r.source['id'], 'taskVersion': 'stale'})
        assert denied.status_code == 409
        assert r.client.list.await_count == 0
        # Existing clients may omit versions; the server still freezes and
        # compares both snapshots around the fresh provider read.
        resumed = client.post(path + '/confirm-file', json={'fileId': r.source['id']})
        assert resumed.status_code == 200 and resumed.json()['state'] == 'pending_organize'


@pytest.mark.parametrize(("state", "reason", "action"), [
    ("pending_search", "identity_coordinates_review", "choose_source_or_mapping"),
    ("transferring", "identity_original_transfer_review", "reconcile_provider"),
    ("pending_search", "identity_delivery_terms_missing", "review_delivery_configuration"),
    ("waiting_resource", None, "wait_for_resource"),
])
def test_offline_audit_distinguishes_v2_review_from_normal_waiting(recovery, state, reason, action):
    from tools.task_recovery_audit import audit

    task_id = recovery.task["id"]
    recovery.conn.execute(
        "UPDATE pipeline_task SET state=?, delivery_hold_reason=? WHERE id=?", (state, reason, task_id),
    )
    if reason:
        recovery.conn.execute(
            "INSERT INTO episode_identity_review(task_id,reason,detail_code) VALUES (?,?,'synthetic')",
            (task_id, reason),
        )
    before = recovery.conn.total_changes
    report = audit(recovery.conn)
    if reason:
        assert report["waiting"] == []
        row, = report["items"]
        assert row["holdCode"] == reason and row["identityDetailCode"] == "synthetic"
        assert row["holdReason"]
    else:
        assert report["items"] == []
        row, = report["waiting"]
    assert row["id"] == task_id and row["action"] == action
    assert recovery.conn.total_changes == before
    recovery.client.list.assert_not_called()


def test_diagnostics_correlates_saved_transfer_facts_without_sharing_secrets(recovery):
    from app.job_center.diagnostics import job_diagnostics

    r = recovery
    task_id, transfer_id = r.task["id"], r.transfer["id"]
    checked = iso(utcnow())
    r.conn.execute("UPDATE transfer_job SET provider_checked_at=? WHERE id=?", (checked, transfer_id))
    # This models a migrated original request whose current task no longer has a transfer pointer.
    r.conn.execute("UPDATE pipeline_task SET transfer_job_id=NULL WHERE id=?", (task_id,))
    r.conn.execute("DELETE FROM transfer_job_task WHERE task_id=?", (task_id,))
    r.conn.execute(
        """INSERT INTO episode_cutover_request(transfer_id,drive_id,source_hash,files_json)
           VALUES(?,?,?,'[]')""", (transfer_id, r.context.drive_id, r.transfer["share_hash"]),
    )
    r.conn.execute("INSERT INTO episode_cutover_owner(task_id,transfer_id) VALUES(?,?)", (task_id, transfer_id))
    r.conn.execute(
        """INSERT INTO pipeline_event(id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
           VALUES('test-event',?,?,'transfer','failed','failed','warning',?,?)""",
        (task_id, r.task['subscription_id'], "password=fixture-password https://115.com/s/private-share", checked),
    )
    before = r.conn.total_changes
    report = job_diagnostics(r.conn, {
        "id": "media:" + task_id, "domainTaskId": task_id, "updatedAt": checked, "state": "failed",
        "events": [{"id": "test-event", "createdAt": checked, "toState": "failed",
                    "detail": "password=fixture-password", "shareUrl": "https://115.com/s/private-share",
                    "accessCode": "fixture-code"}],
    })
    assert report.taskId == task_id
    assert any(row.id == transfer_id and row.at == checked and row.stage == "provider_check" for row in report.entries)
    assert any(row.id == "test-event" for row in report.entries)
    assert all(secret not in report.model_dump_json() for secret in
               ("fixture-password", "private-share", "fixture-code", r.source["path"], r.source["pickcode"]))
    assert r.conn.total_changes == before
    r.client.list.assert_not_called()


@pytest.mark.parametrize(("lifecycle", "provider", "prepared", "reason", "expected"), [
    ("pending", None, False, "identity_prior_acquisition_requires_reconciliation", "prior_result_unverified"),
    ("pending", None, False, "unrelated_reason", "submission_unknown"),
    ("submitting", None, True, "unrelated_reason", "submission_unknown"),
    ("transferring", "pending", True, None, "submitted"),
    ("transferring", "duplicate", True, None, "duplicate_unresolved"),
    ("transferring", "failed", True, None, "failed"),
    ("transferring", "completed", True, None, "provider_completed"),
    ("completed", "completed", True, None, "completed"),
])
def test_diagnostic_default_is_not_a_submission_event(recovery, lifecycle, provider, prepared, reason, expected):
    from app.job_center.diagnostics import job_diagnostics
    from app.job_center.media_projection import MediaJobProjection

    r = recovery
    at = iso(utcnow())
    task_id, transfer_id = r.task["id"], r.transfer["id"]
    r.conn.execute("""UPDATE transfer_job SET state=?,receive_phase='submitted', submitted_at=?,
        provider_receive_state=?, provider_checked_at=?,provider_terminal_at=?, discovered_files_json='[]'
        WHERE id=?""", (lifecycle, at if prepared else None, provider, at if provider else None,
                        at if provider in {"failed", "completed"} else None, transfer_id))
    r.conn.execute("UPDATE pipeline_task SET transfer_job_id=?,failure_code=? WHERE id=?", (transfer_id, reason, task_id))
    r.conn.commit()
    baseline = r.conn.total_changes
    job = {"id": "media:" + task_id, "domainTaskId": task_id, "updatedAt": at, "state": "failed", "events": []}
    entries = [e for e in job_diagnostics(r.conn, job).entries if e.source == "transfer"]
    assert not any(e.stage == "submitted" for e in entries)
    assert any(e.stage == "created" for e in entries)
    assert any(e.stage == "submit_prepared" for e in entries) is prepared
    assert any(e.stage == "provider_check" for e in entries) is bool(provider)
    assert any(e.stage == "provider_terminal" for e in entries) is (provider in {"failed", "completed"})
    assert [e.state for e in entries if e.stage == "transfer_snapshot"] == [expected]
    view = MediaJobProjection(r.conn, r.engine.store)._transfer_summary(r.engine.store.get_task(task_id))
    assert view and view["transferState"] == expected and not view["canResubmit"]
    assert r.conn.total_changes == baseline
    r.client.list.assert_not_called()


@pytest.mark.parametrize(("response","remote","expected"), [
    ({"accepted": False, "duplicate": True}, "previous-attempt", "duplicate_unresolved"),
    ({"accepted": False, "duplicate": True}, None, "duplicate_unresolved"),
    ({"accepted": False}, "previous-attempt", "submission_unknown"),
    ({"accepted": True, "provider_file_refs": [{"id":"fixture-private-file"}]}, None, "submitted"),
    ({"providerState": "failed", "accepted": False}, "stale", "failed"),
    ({"providerFileRefs": [{"id":"fixture-private-file"}]}, "stale", "submission_unknown"),
    ({"accepted":"true","provider_state":{"malformed": True}}, None, "submission_unknown"),
    ('{"accepted":true}', "stale", "submission_unknown"),
])
def test_legacy_saved_result_is_projected_without_exporting_raw_fields(recovery, response, remote, expected):
    from app.routes.jobs import create_router as jobs_router
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore

    r = recovery
    task_id, transfer_id = r.task["id"], r.transfer["id"]
    raw = json.dumps({"result": response, "note":"fixture-private-secret"})
    r.conn.execute("""UPDATE transfer_job SET state='transferring',receive_phase='submitted',submitted_at=?,
        provider_receive_state=NULL,provider_receive_id=?,submit_result_json=?,discovered_files_json='[]'
        WHERE id=?""", (iso(), remote, raw, transfer_id))
    r.conn.execute("UPDATE pipeline_task SET transfer_job_id=?,failure_code=NULL,state='failed' WHERE id=?", (transfer_id, task_id))
    r.conn.commit()
    before = r.conn.total_changes
    api = FastAPI()
    api.include_router(jobs_router(SimpleNamespace(db_conn=SimpleNamespace(connection=lambda:r.conn),
        job_read_model=JobReadModel(r.conn,JobStore(r.conn),tasks=r.engine.store))))
    url = f"/api/v1/jobs/media:{task_id}"
    with TestClient(api) as client:
        detail = client.get(url)
        diag = client.get(url+"/diagnostics")
        exported = client.get(url+"/diagnostics?download=true")
    assert detail.status_code == diag.status_code == exported.status_code == 200
    assert detail.json()["transferState"] == expected and not detail.json().get("canResubmit", False)
    assert exported.json() == diag.json() and "attachment;" in exported.headers["Content-Disposition"]
    assert [e["state"] for e in exported.json()["entries"] if e["stage"]=="transfer_snapshot"] == [expected]
    assert all(value not in exported.text for value in ("fixture-private-file","fixture-private-secret","previous-attempt","stale"))
    assert r.conn.total_changes == before
    r.client.list.assert_not_called()


@pytest.mark.parametrize(("transfer_failure","other_task_failure","expected"), [
    ("offline_unconfirmed", "share_receive_rejected", "submission_unknown"),
    ("share_unavailable_uncertain", "offline_link_rejected", "submission_unknown"),
    ("provider_receive_failed", "offline_unconfirmed", "failed"),
])
def test_local_transfer_failure_is_not_automatically_a_negative_receipt(recovery, transfer_failure, other_task_failure, expected):
    from app.routes.jobs import create_router as jobs_router
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore

    r = recovery
    task_id, transfer_id = r.task["id"], r.transfer["id"]
    saved = r.engine.store.update_transfer(transfer_id, state="failed", failure_code=transfer_failure)
    assert saved["state"] == saved["receive_phase"] == "failed"
    r.conn.execute("UPDATE pipeline_task SET transfer_job_id=?,state='failed',failure_code=? WHERE id=?",
                   (transfer_id, other_task_failure, task_id))
    r.conn.commit()
    before = r.conn.total_changes
    api = FastAPI()
    api.include_router(jobs_router(SimpleNamespace(db_conn=SimpleNamespace(connection=lambda:r.conn),
        job_read_model=JobReadModel(r.conn, JobStore(r.conn), tasks=r.engine.store))))
    url = f"/api/v1/jobs/media:{task_id}"
    with TestClient(api) as client:
        detail = client.get(url).json()
        diagnostic = client.get(url+"/diagnostics").json()
        exported = client.get(url+"/diagnostics?download=true").json()
    assert detail["state"] == "failed" and detail["transferState"] == expected and not detail.get("canResubmit",False)
    assert exported == diagnostic and [e["state"] for e in exported["entries"] if e["stage"]=="transfer_snapshot"] == [expected]
    assert r.conn.total_changes == before and r.engine.store.get_transfer(transfer_id)["state"]=="failed"
    r.client.list.assert_not_called()

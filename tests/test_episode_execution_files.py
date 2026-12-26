"""The real transfer boundary persists proof and state in one transaction."""
import asyncio
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.pipeline_store import PipelineStore
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.execution_files import received_files_exclude_target,settle_received_files,settle_received_files_async
from app.services.episode_identity.permit import attach_identity_proof
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_identity_context import bound as bound, prepared_permit
from test_pipeline_delivery_context import delivery as delivery


def prepared_statement_permit(bound):
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE')
    sources=EpisodeSourceStore(conn)
    identifier=sources.prepare(proof.claim.origin_id,proof.claim.series_id)[0]
    sources.confirm(identifier,expected_revision=1,mode='seasonal',episodes=(1,))
    proof=EpisodeResolver(conn).resolve(sources.claim(identifier,episodes=(1,)))
    # This fixture now selects the immutable V2 statement, rather than the
    # older mutable-origin fingerprint used by the compatibility fixture.
    conn.execute('''UPDATE resource_candidate SET origin_evidence_sha256=?
        WHERE id=(SELECT selected_candidate_id FROM pipeline_task WHERE id=?)''',(proof.claim.source_sha256,task['id']))
    attach_identity_proof(conn,reservation,task['id'],proof)
    conn.commit()
    return conn,service,task,reservation


def received(bound, names=('沧元图 S02E01.mkv',), *, complete=False,selected_file_ids=()):
    conn,service,task,reservation=prepared_statement_permit(bound)
    if selected_file_ids:
        with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',(json.dumps(selected_file_ids),service.get(reservation).transfer_job_id))
    service.authorize_submit(reservation,task['id'],'received-test',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    transfer=service.get(reservation).transfer_job_id
    root=json.loads(task['delivery_context_json'])['transfer_target_dir']
    files=[{'id':f'file-{n}','name':name,'path':f'{root}/{name}','size':100,'pickcode':f'pick-{n}'} for n,name in enumerate(names)]
    with conn:
        conn.execute("UPDATE pipeline_task SET state='transferring' WHERE id=?",(task['id'],))
        conn.execute("UPDATE transfer_job SET state='completed',receive_phase='completed',discovered_files_json=?,submit_result_json=? WHERE id=?",
            (json.dumps(files),json.dumps({'snapshotTruncated':not complete}),transfer))
    return conn,task,transfer,files


def test_received_selection_and_evidence_commit_together_off_event_loop(bound):
    conn,task,transfer,files=received(bound)
    assert asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    current=conn.execute('SELECT * FROM pipeline_task WHERE id=?',(task['id'],)).fetchone()
    assert current['state']=='pending_organize' and current['cloud_file_id']==files[0]['id']
    assert current['transferred_cloud_file_id']==files[0]['id']
    evidence=conn.execute('SELECT * FROM episode_task_file_evidence WHERE task_id=?',(task['id'],)).fetchone()
    assert evidence['file_id']==files[0]['id']
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard WHERE transfer_job_id=?',(transfer,)).fetchone()[0]==1
    assert not conn.in_transaction


def test_caption_change_after_permission_does_not_rewrite_original_file_proof(bound):
    conn,task,_,_=received(bound)
    with conn:conn.execute("UPDATE resource_origin SET title='沧元图 S03E01' WHERE id=(SELECT origin_id FROM resource_candidate WHERE task_id=?)",(task['id'],))
    assert asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    proof=json.loads(conn.execute('SELECT source_claim_json FROM episode_original_file_observation').fetchone()[0])
    assert proof['season']==2 and proof['episodes']==[1]


@pytest.mark.parametrize('complete',[False,True])
def test_unknown_original_file_cannot_borrow_generated_directory_or_prove_absence(bound,complete):
    conn,task,_,_=received(bound,('release.mkv',),complete=complete)
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    current=conn.execute('SELECT state,failure_code,retryable FROM pipeline_task WHERE id=?',(task['id'],)).fetchone()
    assert tuple(current)==('failed','file_identity_unconfirmed',0)
    assert conn.execute('SELECT count(*) FROM episode_acquisition_conflict').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==0


def test_multiple_original_versions_require_selection_instead_of_largest_file(bound):
    conn,task,_,_=received(bound,('沧元图 S02E01 1080p.mkv','沧元图 S02E01 2160p.mkv'))
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==0


def test_cancel_before_settlement_rolls_back_observation_evidence_and_transition(bound):
    conn,task,_,_=received(bound)
    conn.execute('BEGIN IMMEDIATE')
    def cancel():raise InterruptedError('cancelled')
    with pytest.raises(InterruptedError):settle_received_files(conn,task['id'],checkpoint=cancel)
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_original_file_observation').fetchone()[0]==0
    assert conn.execute('SELECT state FROM pipeline_task WHERE id=?',(task['id'],)).fetchone()[0]=='transferring'
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


def test_consumed_proof_tampering_cannot_select_or_renew_permission(bound):
    conn,task,_,_=received(bound)
    with conn:conn.execute("UPDATE episode_transfer_submission SET proof_sha256='tampered' WHERE task_id=?",(task['id'],))
    with pytest.raises(EpisodeIdentityError,match='consumed_proof_invalid'):
        asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    assert conn.execute('SELECT count(*) FROM episode_original_file_observation').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1
    assert not conn.in_transaction


def test_settlement_requires_callers_transaction(bound):
    conn,task,_,_=received(bound)
    with pytest.raises(RuntimeError,match='caller_transaction'):settle_received_files(conn,task['id'],checkpoint=lambda:None)


def test_transfer_stage_uses_identity_evidence_without_calling_legacy_file_selection(bound,monkeypatch):
    conn,task,_,files=received(bound)
    engine=bound[1];stage=engine.transfer
    legacy=Mock(side_effect=AssertionError('legacy selection cannot prove V2 identity'))
    stage=type(stage)(replace(stage.dependencies,drive=lambda _:({'id':'drive-a'},Mock()),select_file=legacy))
    asyncio.run(stage._confirm_transfer(engine.store.get_task(task['id'])))
    assert engine.store.get_task(task['id'])['cloud_file_id']==files[0]['id']
    assert engine.store.get_task(task['id'])['state']=='pending_organize'
    legacy.assert_not_called()
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==1


@pytest.mark.parametrize('changed', [False,True])
def test_transfer_stage_uses_frozen_provider_request_after_preflight(bound,monkeypatch,changed):
    conn,service,task,reservation=prepared_statement_permit(bound)
    engine=bound[1]
    engine.store.set_fields(task['id'],forced_candidate_id='identity-candidate')
    transfer=service.get(reservation).transfer_job_id
    with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',('["original"]',transfer))

    async def ensure(_target):
        if changed:
            with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',('["different"]',transfer))
        return 'incoming'

    client=SimpleNamespace(ensure_dir_id=AsyncMock(side_effect=ensure),list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={'provider_state':'pending','provider_receive_id':'one','target_cid':'incoming'}))
    monkeypatch.setattr(engine,'_drive',lambda drive_id: ({'id':drive_id},client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task['id'])))
    if changed:
        client.offload.assert_not_awaited()
        assert engine.store.get_task(task['id'])['failure_code']=='identity_submit_request_changed'
    else:
        client.offload.assert_awaited_once_with('https://115.com/s/identity-v2',
            json.loads(task['delivery_context_json'])['transfer_target_dir'],target_cid='incoming',file_ids=['original'])
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


def test_manual_selection_can_choose_one_proven_version_without_bypassing_identity(bound):
    conn,task,_,files=received(bound,('沧元图 S02E01 1080p.mkv','沧元图 S02E01 2160p.mkv'))
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    conn.execute('BEGIN IMMEDIATE')
    assert settle_received_files(conn,task['id'],checkpoint=lambda:None,selected_file_id=files[1]['id'])
    conn.commit()
    assert conn.execute('SELECT file_id FROM episode_task_file_evidence').fetchone()[0]==files[1]['id']
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


def test_conflict_recovery_requires_original_file_positive_proof_and_keeps_the_permit(bound,monkeypatch):
    from app.application.delivery_reservation import DeliveryReservationService
    from app.contracts.episode_identity import IndexEntry,NativeCoordinate,utc_stamp
    from app.services.episode_identity import EpisodeIdentityStore

    conn,task,transfer,files=received(bound,('沧元图 S03E08.mkv',),complete=True)
    engine=bound[1]
    target=bound[-2]
    identities=EpisodeIdentityStore(conn)
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(target,)).fetchone()[0]
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        other=identities.register_native(NativeCoordinate(229192,1,55),tmdb_episode_id=1055)

    def publish(s03_target):
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            head=conn.execute('''SELECT * FROM episode_index_snapshot
                WHERE id=(SELECT active_snapshot_id FROM episode_series WHERE id=?)''',(series,)).fetchone()
            manifest=json.loads(head['manifest_json'])
            manifest['sources'][0]['expectedEpisodeCounts']['1']=2
            manifest['sources'][0]['receivedEpisodeCounts']['1']=2
            other_slot=IndexEntry('seasonal',1,55,other) if s03_target==target else IndexEntry('seasonal',2,1,target)
            identities.publish(series,head['revision'],[IndexEntry('continuous',1,54,target),IndexEntry('continuous',1,55,other),
                other_slot,IndexEntry('seasonal',3,8,s03_target)],
                manifest=manifest,fetched_at=utc_stamp())

    publish(other)
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    original=conn.execute('SELECT * FROM episode_acquisition_conflict').fetchone()
    assert original['state']=='open'
    reservation=engine.store.get_task(task['id'])['delivery_reservation_id']
    service=DeliveryReservationService(conn)
    service.record_outcome(reservation,transfer,str(uuid4()),'completed')
    with conn:conn.execute('UPDATE delivery_reservation SET lease_until=NULL WHERE id=?',(reservation,))
    remote=SimpleNamespace(list=AsyncMock(return_value=[SimpleNamespace(**files[0],is_directory=False)]),offload=AsyncMock())
    monkeypatch.setattr(engine,'_drive',lambda drive_id: ({'id':drive_id},remote))
    recovery=engine.transfer_recovery
    assert recovery.review(task['id']).status=='blocked'
    with pytest.raises(EpisodeIdentityError,match='original_file_target_unconfirmed'):
        asyncio.run(recovery.confirm(task['id'],files[0]['id']))
    remote.list.assert_not_awaited()
    assert conn.execute('SELECT count(*) FROM completed_transfer_recovery').fetchone()[0]==0

    publish(target)
    review=recovery.review(task['id'])
    assert review.status=='ready'
    result=asyncio.run(recovery.confirm(task['id'],files[0]['id'],task_version=review.task_version,
                                       transfer_version=review.transfer_version))
    assert result['state']=='pending_organize'
    conflict=conn.execute('SELECT * FROM episode_acquisition_conflict').fetchone()
    assert (conflict['state'],conflict['revision'],conflict['observation_id'])==('resolved',original['revision']+1,original['observation_id'])
    audit=json.loads(conn.execute("SELECT detail_json FROM episode_identity_event WHERE kind='acquisition_conflict_resolved'").fetchone()[0])
    assert audit['previousObservationId']==original['observation_id']
    assert audit['confirmedObservationId']!=original['observation_id']
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1
    remote.offload.assert_not_awaited()


def test_withdrawn_interpretation_cannot_disambiguate_received_files_after_permission(bound):
    conn,task,_,_=received(bound)
    # Give the file a second finite interpretation; the consumed source's
    # approved seasonal mode currently selects the intended one.
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(bound[-2],)).fetchone()[0]
    from app.contracts.episode_identity import IndexEntry,NativeCoordinate
    from app.services.episode_identity import EpisodeIdentityStore
    conn.execute('BEGIN IMMEDIATE')
    other=EpisodeIdentityStore(conn).register_native(NativeCoordinate(229192,1,1),tmdb_episode_id=1001)
    snapshot=conn.execute('SELECT * FROM episode_index_snapshot WHERE id=(SELECT active_snapshot_id FROM episode_series WHERE id=?)',(series,)).fetchone()
    manifest=json.loads(snapshot['manifest_json'])
    manifest['sources'][0]['expectedEpisodeCounts']['1']=2;manifest['sources'][0]['receivedEpisodeCounts']['1']=2
    manifest['continuousComplete']=False;manifest['seasonalComplete']=False
    EpisodeIdentityStore(conn).publish(series,snapshot['revision'],[IndexEntry('continuous',1,1,other),IndexEntry('continuous',1,54,bound[-2]),IndexEntry('seasonal',2,1,bound[-2])],manifest=manifest,fetched_at=snapshot['fetched_at'])
    statement=conn.execute('SELECT id FROM episode_source_statement').fetchone()[0]
    EpisodeSourceStore(conn).confirm(statement,expected_revision=2,mode='auto')
    conn.commit()
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


@pytest.mark.parametrize('selected_count',[1,2])
def test_selected_subset_never_becomes_an_absence_proof_for_the_whole_share(bound,selected_count):
    from app.contracts.episode_identity import IndexEntry,NativeCoordinate,utc_stamp
    from app.services.episode_identity import EpisodeIdentityStore
    conn,task,_,_=received(bound,('沧元图 S01E55.mkv',),complete=True,selected_file_ids=tuple(f'source-{n}' for n in range(selected_count)))
    store=EpisodeIdentityStore(conn)
    conn.execute('BEGIN IMMEDIATE')
    context=json.loads(task['delivery_context_json']);ep54=context['episode_identity_id']
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(ep54,)).fetchone()[0]
    current=conn.execute('SELECT * FROM episode_series WHERE id=?',(series,)).fetchone()
    manifest=json.loads(conn.execute('SELECT manifest_json FROM episode_index_snapshot WHERE id=?',(current['active_snapshot_id'],)).fetchone()[0])
    manifest['sources'][0]['expectedEpisodeCounts']={'1':2};manifest['sources'][0]['receivedEpisodeCounts']={'1':2}
    ep55=store.register_native(NativeCoordinate(229192,1,55),tmdb_episode_id=1055)
    store.publish(series,current['revision'],[IndexEntry('continuous',1,54,ep54),IndexEntry('continuous',1,55,ep55),
        IndexEntry('seasonal',2,1,ep54),IndexEntry('seasonal',1,55,ep55)],manifest=manifest,fetched_at=utc_stamp())
    conn.commit()
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    observation=conn.execute("SELECT complete FROM episode_original_file_observation WHERE stage='received'").fetchone()
    assert observation['complete']==0
    pipeline = PipelineStore(conn)
    current = pipeline.get_task(task['id'])
    assert not received_files_exclude_target(conn, current, pipeline.get_transfer(current['transfer_job_id']))
    conflict=conn.execute('SELECT * FROM episode_acquisition_conflict').fetchone()
    if selected_count==1:
        assert conflict and conflict['error_code']=='file_target_conflict'
    else:
        assert conflict is None
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


@pytest.mark.parametrize('raw',['null','{}','"file"','[false]','[""]'])
def test_unknown_receive_selection_scope_cannot_become_a_whole_resource_observation(bound,raw):
    conn,task,transfer,_=received(bound)
    with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',(raw,transfer))
    with pytest.raises(EpisodeIdentityError,match='selection_invalid'):
        asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    assert conn.execute('SELECT count(*) FROM episode_original_file_observation').fetchone()[0]==0


@pytest.mark.parametrize('case', ['success', 'hold', 'changed_evidence'])
def test_organizer_directory_fence_uses_callers_sqlite_snapshot(bound, monkeypatch, case):
    """Use the real V2 organize fence and directory write intent on one SQLite connection."""
    from app.application.cloud_directory import ensure_bound_directory
    from app.application.pipeline_delivery_context import DeliveryContextError
    from app.services.pan115 import CloudFile
    from test_v6_cloud_directory import Drive

    conn, task, transfer, files = received(bound)
    assert asyncio.run(settle_received_files_async(conn, task['id'], lambda: None))
    engine = bound[1]
    stage = engine.organize
    current = engine.store.get_task(task['id'])
    drive = Drive()
    source = files[0]
    drive.list = AsyncMock(return_value=[CloudFile(
        source['id'], source['name'], source['path'], source['size'], False,
        pickcode=source['pickcode'],
    )])

    async def mkdir(cid, name):
        assert not conn.in_transaction
        assert cid == drive.parent and name == 'batch'
        drive.writes += 1
        drive.ready = True

    drive.mkdir = mkdir
    fences = []

    async def organize(client, _source, *_args, **options):
        fence = options['side_effect_fence']

        def check():
            owner = conn.in_transaction
            fences.append(owner)
            if owner and case == 'hold':
                conn.execute("UPDATE pipeline_task SET delivery_hold_reason='paused' WHERE id=?",
                             (task['id'],))
            if owner and case == 'changed_evidence':
                conn.execute("UPDATE episode_task_file_evidence SET proof_sha256='stale' WHERE task_id=?",
                             (task['id'],))
            fence()
            assert conn.in_transaction == owner

        assert await ensure_bound_directory(conn, client, 'drive', '/target/batch', check) == 'child'
        assert await ensure_bound_directory(conn, client, 'drive', '/target/batch', check) == 'child'
        return {'cloudPath': source['path']}

    monkeypatch.setattr(stage.organizer, 'organize_task_file', organize)
    operation = stage.organize_one(current, drive, defer_move=False)
    if case == 'success':
        assert asyncio.run(operation)['cloudPath'] == source['path']
        assert fences == [True, False] and drive.writes == 1
        assert conn.execute('SELECT cid FROM cloud_directory_intent').fetchone()[0] == 'child'
    else:
        error, reason = ((DeliveryContextError, 'delivery_task_inactive') if case == 'hold'
                         else (EpisodeIdentityError, 'original_file_evidence_corrupt'))
        with pytest.raises(error, match=reason):
            asyncio.run(operation)
        assert fences == [True] and drive.writes == 0
        assert conn.execute('SELECT count(*) FROM cloud_directory_intent').fetchone()[0] == 0
        assert not engine.store.get_task(task['id'])['delivery_hold_reason']
        assert conn.execute('SELECT proof_sha256 FROM episode_task_file_evidence WHERE task_id=?',
                            (task['id'],)).fetchone()[0] != 'stale'
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard WHERE transfer_job_id=?',
                        (transfer,)).fetchone()[0] == 1


def test_transfer_facts_api_file_proof_is_independent_of_cloud_and_inventory(bound):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db import Database
    from app.routes.jobs import create_router

    conn, task, _, _ = received(bound)
    assert asyncio.run(settle_received_files_async(conn, task["id"], lambda: None))
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(
        config=SimpleNamespace(inventory={}, localMediaRoot="/not-mounted"),
        db_conn=SimpleNamespace(connection=Database.get_connection),
    )))
    before = conn.total_changes
    with TestClient(app) as client:
        for _ in range(2):
            response = client.get(f"/api/v1/jobs/media:{task['id']}/transfer-facts")
            assert response.status_code == 200, response.text
            data=response.json()
            assert (data["fileIdentity"],data["inventory"],data["cloud"]) == ("matched","unverified","unknown")
            assert response.headers["Cache-Control"] == "no-store"
        assert client.get("/api/v1/jobs/media:missing/transfer-facts").status_code == 404
    assert conn.total_changes == before

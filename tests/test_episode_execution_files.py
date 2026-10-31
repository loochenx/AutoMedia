"""The real transfer boundary persists proof and state in one transaction."""
import asyncio
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import json
from unittest.mock import Mock

import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.execution_files import settle_received_files,settle_received_files_async
from app.services.episode_identity.permit import attach_identity_proof
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_identity_context import bound as bound, prepared_permit
from test_pipeline_delivery_context import delivery as delivery


def received(bound, names=('沧元图 S02E01.mkv',), *, complete=False,selected_file_ids=()):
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
    with conn:conn.execute("UPDATE episode_reservation_proof SET proof_sha256='tampered' WHERE task_id=?",(task['id'],))
    with pytest.raises(EpisodeIdentityError,match='consumed_proof_invalid'):
        asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    assert conn.execute('SELECT count(*) FROM episode_original_file_observation').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1
    assert not conn.in_transaction


def test_settlement_requires_callers_transaction(bound):
    conn,task,_,_=received(bound)
    with pytest.raises(RuntimeError,match='caller_transaction'):settle_received_files(conn,task['id'],checkpoint=lambda:None)


def test_transfer_stage_uses_identity_evidence_without_calling_legacy_file_selection(bound,monkeypatch):
    from app.services import episode_identity
    monkeypatch.setattr(episode_identity,'EXECUTION_SUPPORTED',True)
    conn,task,_,files=received(bound)
    engine=bound[1];stage=engine.transfer
    legacy=Mock(side_effect=AssertionError('legacy selection cannot prove V2 identity'))
    stage=type(stage)(replace(stage.dependencies,drive=lambda _:({'id':'drive-a'},Mock()),select_file=legacy))
    asyncio.run(stage._confirm_transfer(engine.store.get_task(task['id'])))
    assert engine.store.get_task(task['id'])['cloud_file_id']==files[0]['id']
    assert engine.store.get_task(task['id'])['state']=='pending_organize'
    legacy.assert_not_called()
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==1


def test_manual_selection_can_choose_one_proven_version_without_bypassing_identity(bound):
    conn,task,_,files=received(bound,('沧元图 S02E01 1080p.mkv','沧元图 S02E01 2160p.mkv'))
    assert not asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    conn.execute('BEGIN IMMEDIATE')
    assert settle_received_files(conn,task['id'],checkpoint=lambda:None,selected_file_id=files[1]['id'])
    conn.commit()
    assert conn.execute('SELECT file_id FROM episode_task_file_evidence').fetchone()[0]==files[1]['id']
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1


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

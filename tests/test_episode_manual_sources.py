"""Hand-picking cannot manufacture original evidence or skip finite identity."""
from dataclasses import replace
import json
import sqlite3
import asyncio
import threading

import pytest

from app.contracts.episode_identity import EpisodeIdentityError,NativeCoordinate,utc_stamp
from app.contracts.episode_metadata import ProviderEpisode
from app.job_center.store import JobStore
from app.services.episode_identity.candidates import candidate_proof,identity_resource_rows,proofs_for_target
from app.services.episode_identity.manual_sources import capture_share_files
from app.services.episode_identity.manual_preview import save_preview
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from test_episode_task_creation import enable
from test_episode_identity_context import bound as bound
from test_pipeline_delivery_context import delivery as delivery

URL='https://115.com/s/identity-hand-picked?password=a1b2'


def track_file_connections(monkeypatch):
    class TrackedConnection(sqlite3.Connection):
        closed=False
        def close(self):
            self.closed=True
            super().close()
    connect=sqlite3.connect
    owners=[]
    def tracked(*args,**kwargs):
        own=connect(*args,**kwargs,factory=TrackedConnection);owners.append(own);return own
    monkeypatch.setattr('app.file_work.sqlite3.connect',tracked)
    return owners


@pytest.fixture
def waiting(bound,monkeypatch):
    conn,engine,old,subscription,series=enable(bound,monkeypatch)
    with conn:conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?",(old['id'],))
    task,_=engine.store.create_task(subscription,2,1)
    task=engine.store.set_fields(task['id'],state='waiting_resource')
    return conn,engine,task,subscription,series


def scan(waiting,files=None,*,complete=False):
    conn,_,task,subscription,_=waiting
    context=json.loads(task['delivery_context_json'])
    jobs=JobStore(conn)
    job=jobs.enqueue(module='resources',kind='share_cherry_pick',title='manual',source='manual',
        target_type='subscription',target_id=subscription['id'],mode='share',metadata={'url':URL})['job']
    files=files or [{'fileId':'f54','parents':['真实目录'],'name':'沧元图 S01E54.mkv','size':54}]
    conn.execute('BEGIN IMMEDIATE')
    rows=save_preview(conn,subscription,job['id'],URL,context['drive_id'],files,complete,lambda:None)
    conn.commit();jobs.finish(job['id'],'succeeded','done')
    return rows,job['id']


def test_manual_pack_uses_server_observation_not_the_browser_filename_and_never_submits_network(waiting):
    conn,engine,task,subscription,_=waiting
    rows,job=scan(waiting)
    assert rows[0]['selected'] and rows[0]['fileId']=='f54'
    result=engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54','fileName':'伪造文件 S03E999.mkv'}])
    changed=engine.store.get_task(task['id'])
    transfer=engine.store.get_transfer(result['transferId'])
    assert changed['state']=='pending_transfer' and transfer['state']=='pending'
    assert transfer['selected_file_ids']==['f54']
    assert not conn.execute('SELECT 1 FROM delivery_transfer_submit_guard').fetchone()
    candidate=engine.store.selected_candidate(task['id'])
    assert candidate['title']=='真实目录/沧元图 S01E54.mkv' and candidate['origin_id']
    scope=conn.execute('SELECT * FROM episode_manual_source_scope').fetchone()
    assert scope['task_id']==task['id'] and scope['scan_job_id']==job and scope['original_file_id']=='f54'
    conn.execute('BEGIN')
    proof=candidate_proof(conn,changed,candidate)
    assert proof.targets==(json.loads(task['delivery_context_json'])['episode_identity_id'],)
    # A manual demand does not seed a global automatic resource for other tasks.
    assert identity_resource_rows(conn,proof.targets[0])==[]
    assert proofs_for_target(conn,proof.targets[0],origin_id=candidate['origin_id'])==[]
    assert proofs_for_target(conn,proof.targets[0],origin_id=candidate['origin_id'],task_id='another-demand')==[]
    conn.rollback()


@pytest.mark.parametrize('kind',['unobserved','unscanned','foreign_file'])
def test_manual_files_must_come_from_actual_work_scanning_and_cannot_be_forced(waiting,kind):
    conn,engine,task,subscription,_=waiting
    if kind!='unscanned':
        scan(waiting,[{'fileId':'other','parents':['真实目录'],'name':'灵笼 S01E54.mkv','size':999999999}] if kind=='foreign_file' else None)
    before=tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in
        ('resource_item','resource_origin','resource_candidate','episode_source_statement','transfer_job'))
    with pytest.raises(ValueError,match='未提交转存'):
        engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'other' if kind=='foreign_file' else 'unobserved',
            'fileName':'沧元图 S01E54.mkv'}])
    assert engine.store.get_task(task['id'])['state']=='waiting_resource'
    assert tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in
        ('resource_item','resource_origin','resource_candidate','episode_source_statement','transfer_job'))==before


def test_multiple_proven_files_require_choice_and_never_choose_the_largest_as_identity(waiting):
    rows,_=scan(waiting,[{'fileId':'small','parents':[],'name':'沧元图 S01E54.1080p.mkv','size':10},
        {'fileId':'large','parents':[],'name':'沧元图 S01E54.2160p.mkv','size':10000000}])
    row=rows[0]
    assert len(row['options'])==2 and row['fileId'] is None and not row['selected']
    assert row['status']=='identity_review'


def test_candidate_failure_rolls_back_resource_proof_task_and_transfer_together(waiting):
    conn,engine,task,subscription,_=waiting;scan(waiting)
    with conn:conn.execute("CREATE TRIGGER reject_manual_candidate BEFORE INSERT ON resource_candidate BEGIN SELECT RAISE(ABORT,'candidate-failed'); END")
    with pytest.raises(sqlite3.IntegrityError,match='candidate-failed'):
        engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}])
    assert not conn.in_transaction and engine.store.get_task(task['id'])['state']=='waiting_resource'
    assert not conn.execute('SELECT 1 FROM episode_manual_source_scope').fetchone()
    assert not conn.execute("SELECT 1 FROM resource_origin WHERE provider='manual_identity'").fetchone()
    assert not conn.execute('SELECT 1 FROM transfer_job').fetchone()


def test_success_keeps_the_callers_transaction_open_for_common_rollback(waiting):
    conn,engine,task,subscription,_=waiting;scan(waiting)
    conn.execute('BEGIN IMMEDIATE')
    engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}])
    assert conn.in_transaction and engine.store.get_task(task['id'])['state']=='pending_transfer'
    conn.rollback()
    assert engine.store.get_task(task['id'])['state']=='waiting_resource'
    assert not conn.execute('SELECT 1 FROM resource_candidate').fetchone()
    assert not conn.execute('SELECT 1 FROM transfer_job').fetchone()


def test_async_pack_commit_uses_an_independent_file_thread_connection(waiting,monkeypatch):
    from app.services.episode_identity import manual_command
    conn,engine,task,subscription,_=waiting;scan(waiting)
    actual=manual_command.attach_manual_source;owners=[]
    track_file_connections(monkeypatch)
    def observed(own,*args,**kwargs):
        assert own is not conn and threading.get_ident()!=threading.main_thread().ident
        owners.append(own)
        return actual(own,*args,**kwargs)
    monkeypatch.setattr(manual_command,'attach_manual_source',observed)
    result=asyncio.run(engine.commit_manual_pack_async(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}]))
    assert result['fileCount']==1 and engine.store.get_task(task['id'])['state']=='pending_transfer'
    assert owners
    assert owners[0].closed
    assert not conn.in_transaction


def test_cancel_drains_the_file_owner_and_rolls_back_prepared_sources(waiting,monkeypatch):
    from app.services.episode_identity import manual_command
    conn,engine,task,subscription,_=waiting;scan(waiting)
    actual=manual_command.attach_manual_source;started=threading.Event();release=threading.Event();owners=[]
    track_file_connections(monkeypatch)
    def pause(own,*args,**kwargs):
        owners.append(own);result=actual(own,*args,**kwargs)
        started.set();assert release.wait(5);return result
    monkeypatch.setattr(manual_command,'attach_manual_source',pause)
    async def run():
        command=asyncio.create_task(engine.commit_manual_pack_async(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}]))
        assert await asyncio.to_thread(started.wait,5)
        command.cancel();await asyncio.sleep(0);release.set()
        with pytest.raises(asyncio.CancelledError):await command
    asyncio.run(run())
    assert engine.store.get_task(task['id'])['state']=='waiting_resource'
    assert not conn.execute('SELECT 1 FROM episode_manual_source_scope').fetchone()
    assert not conn.execute('SELECT 1 FROM transfer_job').fetchone()
    assert owners[0].closed


@pytest.mark.parametrize('clear',['completed','subscription'])
def test_clearing_job_history_keeps_real_scanning_evidence_after_a_file_is_selected(waiting,clear):
    conn,engine,task,subscription,_=waiting;_,job=scan(waiting)
    engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}])
    jobs=JobStore(conn)
    if clear=='completed':jobs.clear_completed()
    else:jobs.clear_subscription_history(subscription['id'],keep_job_id='new-restart',pipeline_task_ids=[])
    row=conn.execute('SELECT history_hidden_at FROM job_run WHERE id=?',(job,)).fetchone()
    assert row and row['history_hidden_at']
    assert conn.execute('SELECT 1 FROM episode_manual_pack_scan WHERE job_id=?',(job,)).fetchone()
    assert conn.execute('SELECT 1 FROM episode_manual_source_scope WHERE scan_job_id=?',(job,)).fetchone()
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_clearing_unconsumed_scan_can_remove_its_temporary_listing_without_affecting_tasks(waiting):
    conn,engine,task,_,_=waiting;_,job=scan(waiting)
    JobStore(conn).clear_completed()
    assert not conn.execute('SELECT 1 FROM job_run WHERE id=?',(job,)).fetchone()
    assert not conn.execute('SELECT 1 FROM episode_manual_pack_scan WHERE job_id=?',(job,)).fetchone()
    assert engine.store.get_task(task['id'])['state']=='waiting_resource'


def test_cancel_at_preview_settlement_does_not_leave_a_trusted_listing(waiting):
    conn,_,task,subscription,_=waiting
    jobs=JobStore(conn);job=jobs.enqueue(module='resources',kind='share_cherry_pick',title='manual',source='manual',metadata={'url':URL})['job']
    context=json.loads(task['delivery_context_json'])
    def stop():raise InterruptedError('cancelled')
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(InterruptedError,match='cancelled'):
        save_preview(conn,subscription,job['id'],URL,context['drive_id'],[],False,stop)
    conn.rollback()
    assert not conn.execute('SELECT 1 FROM episode_manual_pack_scan').fetchone()


def test_batch_binding_validation_does_not_grow_queries_per_task(waiting):
    from app.application.pipeline_delivery_context import FrozenDeliveryContextV2,validate_episode_bindings
    conn,engine,original,subscription,_=waiting
    engine.store.set_fields(original['id'],state='cancelled')
    contexts=[]
    for _number in range(50):
        task,_=engine.store.create_task(subscription,2,1)
        contexts.append((task,FrozenDeliveryContextV2(**json.loads(task['delivery_context_json']))))
        engine.store.set_fields(task['id'],state='completed')
    def count(size):
        queries=[];conn.execute('BEGIN');conn.set_trace_callback(queries.append)
        try:validate_episode_bindings(conn,contexts[:size])
        finally:conn.set_trace_callback(None);conn.rollback()
        return len(queries)
    assert count(1)==count(50)==3


def test_offline_link_uses_its_real_filename_instead_of_the_chosen_subscription_title(waiting):
    conn,engine,task,_,_=waiting
    link='ed2k://|file|沧元图.S01E54.mkv|54|'+'a'*32+'|/'
    changed=engine.store.attach_manual_candidate(task['id'],link,'系统生成 S02E01',work_title='系统指定作品')
    assert changed['state']=='pending_transfer'
    candidate=engine.store.selected_candidate(task['id'])
    assert candidate['title']=='沧元图.S01E54.mkv'
    conn.execute('BEGIN');assert candidate_proof(conn,changed,candidate).status=='resolved';conn.rollback()


def test_message_preview_matches_stable_identity_across_native_request_coordinates_and_does_not_write(waiting):
    conn,engine,task,subscription,_=waiting
    link='ed2k://|file|沧元图.S01E54.mkv|54|'+'a'*32+'|/'
    before=conn.total_changes
    preview=engine.preview_message_links(link,[subscription['id']])
    assert preview['rows'][0]['matches'][0]['fills'][0]['taskId']==task['id']
    assert preview['rows'][0]['matches'][0]['titleAgrees']
    assert conn.total_changes==before and not conn.in_transaction
    result=engine.commit_message_links(link,[{'url':link,'subscriptionId':subscription['id'],'taskIds':[task['id']]}])
    assert result['attachedTaskCount']==1
    assert engine.store.selected_candidate(task['id'])['title']=='沧元图.S01E54.mkv'


@pytest.mark.parametrize('changed',['selection','scope'])
def test_submit_boundary_rechecks_manual_demand_and_the_selected_original_statement(waiting,changed):
    from app.application.delivery_reservation import DeliveryReservationService
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.services.episode_identity.permit import attach_identity_proof
    conn,engine,task,subscription,_=waiting;scan(waiting)
    result=engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}])
    task=engine.store.get_task(task['id']);candidate=engine.store.selected_candidate(task['id'])
    context=json.loads(task['delivery_context_json'])
    conn.execute('BEGIN');proof=candidate_proof(conn,task,candidate);conn.rollback()
    service=DeliveryReservationService(conn)
    reserved=service.reserve(ReservationRequest(task['id'],context['root_id'],context['binding_version'],context['drive_id'],
        'tv',task['tmdb_id'],task['season'],task['episode'],resource_share_hash(URL)))
    service.bind_transfer(reserved.reservation.id,task['id'],result['transferId'])
    conn.execute('BEGIN IMMEDIATE')
    if changed=='selection':conn.execute("UPDATE resource_candidate SET origin_evidence_sha256='changed' WHERE id=?",(candidate['id'],))
    else:
        old=conn.execute("SELECT id FROM pipeline_task WHERE state='cancelled' LIMIT 1").fetchone()[0]
        conn.execute('UPDATE episode_manual_source_scope SET task_id=? WHERE origin_id=?',(old,candidate['origin_id']))
    with pytest.raises(EpisodeIdentityError,match='identity_selected_source_changed' if changed=='selection' else 'identity_manual_source_scope_changed'):
        attach_identity_proof(conn,reserved.reservation.id,task['id'],proof)
    assert not conn.execute('SELECT 1 FROM delivery_transfer_submit_guard').fetchone()
    conn.rollback()


def test_manual_file_selection_must_still_match_the_observation_before_permission(waiting):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError, DeliveryReservationService
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.pipeline_store import utcnow

    conn,engine,task,subscription,_=waiting
    scan(waiting)
    result=engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'f54'}])
    task=engine.store.get_task(task['id'])
    candidate=engine.store.selected_candidate(task['id'])
    context=json.loads(task['delivery_context_json'])
    conn.execute('BEGIN');proof=candidate_proof(conn,task,candidate);conn.rollback()
    service=DeliveryReservationService(conn)
    request=ReservationRequest(task['id'],context['root_id'],context['binding_version'],context['drive_id'],
        'tv',task['tmdb_id'],task['season'],task['episode'],resource_share_hash(URL))
    reservation=service.reserve(request,identity_proof=proof).reservation.id
    service.bind_transfer(reservation,task['id'],result['transferId'])
    with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',('["wrong"]',result['transferId']))
    deadline=utcnow()+timedelta(minutes=2)
    with pytest.raises(DeliveryReservationError,match='identity_manual_file_selection_changed'):
        service.authorize_submit(reservation,task['id'],'manual-worker',lease_until=deadline)
    assert not conn.execute('SELECT 1 FROM delivery_transfer_submit_guard').fetchone()
    with conn:conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',('["f54"]',result['transferId']))
    assert service.authorize_submit(reservation,task['id'],'manual-worker',lease_until=deadline).action=='submit_once'
    assert service.assert_submit_active(reservation,task['id']).selected_file_ids==('f54',)


def test_failed_message_batch_does_not_leave_earlier_tasks_scheduled(waiting):
    conn,engine,task,subscription,_=waiting
    link='ed2k://|file|沧元图.S01E54.mkv|54|'+'a'*32+'|/'
    bad='ed2k://|file|灵笼.S01E54.mkv|54|'+'b'*32+'|/'
    with pytest.raises(ValueError):
        engine.commit_message_links(link+'\n'+bad,[{'url':link,'subscriptionId':subscription['id'],'taskIds':[task['id']]},
            {'url':bad,'subscriptionId':subscription['id'],'taskIds':[task['id']]}])
    assert engine.store.get_task(task['id'])['state']=='waiting_resource'
    assert not conn.execute('SELECT 1 FROM resource_candidate').fetchone()
    assert not conn.execute('SELECT 1 FROM episode_manual_source_scope').fetchone()


def test_async_message_preview_and_commit_each_close_their_independent_owner(waiting,monkeypatch):
    conn,engine,task,subscription,_=waiting
    owners=track_file_connections(monkeypatch)
    link='ed2k://|file|沧元图.S01E54.mkv|54|'+'a'*32+'|/'
    preview=asyncio.run(engine.preview_message_links_async(link,[subscription['id']]))
    assert preview['rows'][0]['matches'][0]['fills'][0]['taskId']==task['id']
    assert not conn.execute('SELECT 1 FROM episode_manual_source_scope').fetchone()
    result=asyncio.run(engine.commit_message_links_async(link,[{'url':link,'subscriptionId':subscription['id'],'taskIds':[task['id']]}]))
    assert result['attachedTaskCount']==1 and len(owners)==2 and all(owner.closed for owner in owners)
    assert engine.store.get_task(task['id'])['state']=='pending_transfer' and not conn.in_transaction


def test_new_finite_ambiguity_blocks_manual_selection_without_rewriting_old_request(waiting):
    conn,engine,task,subscription,_=waiting
    conn.execute('BEGIN')
    meta=EpisodeMetadataStore(conn);_,value=meta.current(229192)
    conn.rollback()
    part=value.seasons[0]
    first=ProviderEpisode(999001,NativeCoordinate(229192,1,1),'首集','2000-01-01')
    changed=replace(value,fetched_at=utc_stamp(),seasons=(replace(part,expected_count=2,episodes=(first,*part.episodes)),))
    conn.execute('BEGIN IMMEDIATE');meta.save(changed,expected_revision=1);publish_observations(conn,229192);conn.commit()
    rows,_=scan(waiting,[{'fileId':'ambiguous','parents':[],'name':'沧元图 S02E01.mkv','size':999}])
    assert rows[0]['status']=='identity_review' and not rows[0]['options']
    with pytest.raises(ValueError,match='未提交转存'):
        engine.commit_manual_pack(subscription['id'],URL,[{'taskId':task['id'],'fileId':'ambiguous'}])
    current=engine.store.get_task(task['id'])
    assert current['delivery_context_json']==task['delivery_context_json'] and current['state']=='waiting_resource'


def test_share_capture_rejects_traversal_duplicates_and_generated_context_never_fills_a_name():
    with pytest.raises(EpisodeIdentityError,match='path_invalid'):
        capture_share_files([{'fileId':'file','name':'file.mkv','parents':['..']}])
    with pytest.raises(EpisodeIdentityError,match='identity_invalid'):
        capture_share_files([{'fileId':'same','name':'1.mkv','parents':[]},{'fileId':'same','name':'2.mkv','parents':[]}])


def test_pack_receipt_replays_same_authorization_before_rechecking_mutable_tasks(waiting):
    from app.services.episode_identity.manual_command import pack_operation_receipt
    conn, engine, task, subscription, _ = waiting
    scan(waiting)
    operation_id = "08596017-bcfa-4b75-8c6f-90c3acebde91"
    args = subscription["id"], URL, [{"taskId": task["id"], "fileId": "f54"}]
    first = asyncio.run(engine.commit_manual_pack_async(*args, operation_id=operation_id))
    assert first["episodeCount"] == first["fileCount"] == 1
    assert pack_operation_receipt(conn, subscription["id"], operation_id) == first
    assert pack_operation_receipt(conn, "another-subscription", operation_id) is None
    assert asyncio.run(engine.commit_manual_pack_async(*args, operation_id=operation_id)) == first
    with pytest.raises(ValueError, match="绑定其他文件"):
        asyncio.run(engine.commit_manual_pack_async(
            subscription["id"], URL, [{"taskId": task["id"], "fileId": "different"}], operation_id=operation_id,
        ))
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0


@pytest.mark.parametrize('name', ['沧元图 S01E54-55.mkv', '沧元图 S01E54.nfo', '另一作品 S01E54.mkv'])
def test_manual_pack_does_not_offer_an_unusable_file_for_the_gap(waiting, name):
    # Same stable episode and matching byte size can't turn a compound file,
    # sidecar or unrelated work into an eligible source.
    rows, _ = scan(waiting, [{'fileId': 'entry', 'name': name, 'parents': [], 'size': 54}])
    assert len(rows) == 1
    assert rows[0]['options'] == []
    assert rows[0]['status'] == 'identity_review'
    assert rows[0]['fileId'] is None and not rows[0]['selected']

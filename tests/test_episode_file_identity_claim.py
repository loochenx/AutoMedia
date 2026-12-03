"""Contradictory source numbering cannot assign one cloud file to two episodes."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.application.delivery_reservation import DeliveryReservationService
from app.application.pipeline_delivery_context import freeze_episode_context
from app.contracts.delivery_reservation import ReservationRequest
from app.contracts.episode_identity import IndexEntry,NativeCoordinate,utc_stamp
from app.domain import resource_share_hash
from app.episode_store import EpisodeCache
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeIdentityStore,EpisodeResolver
from app.services.episode_identity.execution_files import settle_received_files_async
from app.services.episode_identity.files import conflicting_file_identity
from app.services.episode_identity.permit import attach_identity_proof
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_execution_files import received
from test_episode_identity_context import bound as bound
from test_pipeline_delivery_context import delivery as delivery


@pytest.mark.parametrize('shared', [True, False])
def test_conflicting_manual_source_interpretations_stop_before_a_second_file_binding(bound, shared):
    conn,first,transfer,files=received(bound, complete=True)
    engine=bound[1];identities=EpisodeIdentityStore(conn)
    ep54=json.loads(first['delivery_context_json'])['episode_identity_id']
    conn.execute('BEGIN IMMEDIATE')
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(ep54,)).fetchone()[0]
    old=conn.execute('SELECT * FROM episode_index_snapshot WHERE id=(SELECT active_snapshot_id FROM episode_series WHERE id=?)',(series,)).fetchone()
    manifest=json.loads(old['manifest_json'])
    manifest['sources'][0]['expectedEpisodeCounts']['1']=2;manifest['sources'][0]['receivedEpisodeCounts']['1']=2
    ep1=identities.register_native(NativeCoordinate(229192,1,1),tmdb_episode_id=1001)
    snapshot=identities.publish(series,old['revision'],[IndexEntry('continuous',1,1,ep1),IndexEntry('continuous',1,54,ep54),
        IndexEntry('seasonal',1,1,ep1),IndexEntry('seasonal',2,1,ep54)],manifest=manifest,fetched_at=utc_stamp())
    conn.commit()
    assert asyncio.run(settle_received_files_async(conn,first['id'],lambda:None))
    first_evidence=tuple(conn.execute('SELECT * FROM episode_task_file_evidence WHERE task_id=?',(first['id'],)).fetchone())

    primary=bound[4]
    second,_=engine.store.create_task(primary,1,1)
    context=engine._capture_delivery_context(primary,1,1)
    conn.execute('BEGIN IMMEDIATE')
    v2=freeze_episode_context(conn,context,ep1,snapshot,output_naming=primary,quality_policy={})
    identities.bind_task(second['id'],ep1,snapshot)
    conn.execute("UPDATE pipeline_task SET delivery_context_json=?,state='pending_transfer' WHERE id=?",(v2.serialize(),second['id']))
    conn.commit()
    url=engine.store.get_transfer(transfer)['url'] if shared else 'https://115.com/s/identity-v2-other'
    catalog=ResourceCatalog(conn)
    resource,origin=catalog.ingest('telegram','沧元图 S02E01',url,source_key='second-numbering-interpretation')
    catalog.bind_work_identity(resource,primary)
    conn.execute('BEGIN IMMEDIATE')
    sources=EpisodeSourceStore(conn);statement=sources.prepare(origin,series)[0]
    sources.confirm(statement,expected_revision=1,mode='continuous')
    proof=EpisodeResolver(conn).resolve(sources.claim(statement))
    assert proof.targets==(ep1,)
    conn.commit()
    EpisodeCache(conn).replace_tmdb_episodes(229192,[{'season':1,'episode':n,'air_date':'2000-01-01'} for n in (1,54)])
    engine.store.replace_candidates(second['id'],[{'id':'second-candidate','title':'沧元图 S02E01','url':url,
        'resource_id':resource,'origin_id':origin,'origin_evidence_sha256':proof.claim.source_sha256}])
    engine.store.set_fields(second['id'],selected_candidate_id='second-candidate')
    service=DeliveryReservationService(conn)
    reservation=service.reserve(ReservationRequest(second['id'],v2.root_id,v2.binding_version,v2.drive_id,
        'tv',229192,1,1,resource_share_hash(url))).reservation.id
    conn.execute('BEGIN IMMEDIATE');attach_identity_proof(conn,reservation,second['id'],proof);conn.commit()
    if shared:
        with conn:
            conn.execute('INSERT INTO transfer_job_task VALUES(?,?)',(transfer,second['id']))
            conn.execute("UPDATE pipeline_task SET transfer_job_id=?,state='transferring' WHERE id=?",(transfer,second['id']))
        service.bind_transfer(reservation,second['id'],transfer)
    else:
        other=engine.store.find_or_create_transfer(second['id'],url,v2.drive_id,v2.transfer_target_dir)
        with conn:conn.execute('UPDATE resource_candidate SET selected=1 WHERE task_id=?',(second['id'],))
        service.bind_transfer(reservation,second['id'],other['id'])
        service.authorize_submit(reservation,second['id'],'second-worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
        engine.store.update_transfer(other['id'],state='completed',receive_phase='completed',discovered_files=files)

    assert not asyncio.run(settle_received_files_async(conn,second['id'],lambda:None))
    stopped=engine.store.get_task(second['id'])
    assert stopped['state']=='failed' and stopped['failure_code']=='file_target_conflict' and not stopped['retryable']
    assert tuple(conn.execute('SELECT * FROM episode_task_file_evidence WHERE task_id=?',(first['id'],)).fetchone())==first_evidence
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0]==1
    conflict=conn.execute('SELECT error_code,episode_id FROM episode_acquisition_conflict').fetchone()
    assert tuple(conflict)==('complete_files_do_not_contain_target' if shared else 'file_identity_claim_conflict',ep1)
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==(1 if shared else 2)
    if shared:
        observation=conn.execute('''SELECT o.source_claim_json FROM episode_acquisition_conflict c
            JOIN episode_original_file_observation o ON o.id=c.observation_id''').fetchone()[0]
        assert json.loads(observation)['origin_id']!=origin
    conn.execute('BEGIN')
    assert not conflicting_file_identity(conn,transfer,files[0]['id'],ep54)
    plan=conn.execute('EXPLAIN QUERY PLAN SELECT * FROM episode_task_file_evidence WHERE file_id=?',(files[0]['id'],)).fetchall()
    assert any('episode_task_file_reference' in row[3] for row in plan)
    conn.rollback()
    with conn:
        conn.execute('''INSERT INTO transfer_job(id,url,url_hash,share_hash,drive_id,target_dir,transfer_type,state,created_at,updated_at)
            SELECT 'other-account-transfer',url,url_hash,share_hash,'another-account',target_dir,transfer_type,state,created_at,updated_at
            FROM transfer_job WHERE id=?''',(transfer,))
    conn.execute('BEGIN')
    assert not conflicting_file_identity(conn,'other-account-transfer',files[0]['id'],ep1)
    conn.rollback()

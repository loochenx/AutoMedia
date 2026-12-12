"""V2 is recoverable while execution is off; V1 facts keep their exact envelope."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from app.application.pipeline_delivery_context import (
    DeliveryContextError, freeze_episode_context, output_task_projection, validate_delivery_context,
)
from app.contracts.episode_identity import IndexEntry, NativeCoordinate
from app.services.episode_identity import EpisodeIdentityStore
from test_pipeline_delivery_context import delivery  # noqa: F401


@pytest.fixture
def bound(delivery):  # noqa: F811
    conn,engine,root,_movie=delivery
    primary={'id':'primary-series','title':'沧元图','kind':'tv','tmdb_id':229192,'enabled':True,'category':'动漫','first_air_date':'2023-06-22'}
    requested={**primary,'id':'alias-series','title':'沧元图第二季','tmdb_id':987654,'season':2}
    engine.subscription_repo.add(primary);engine.subscription_repo.add(requested)
    identities=EpisodeIdentityStore(conn)
    conn.execute('BEGIN IMMEDIATE')
    series=identities.register_series(229192)
    ep=identities.register_native(NativeCoordinate(229192,1,54),tmdb_episode_id=1054)
    conn.execute("INSERT INTO episode_external_series VALUES(?,?,'manual',?)",(987654,series,datetime.now(timezone.utc).isoformat()))
    conn.execute("INSERT INTO episode_external_alias VALUES(987654,2,1,NULL,?,'active','manual',?)",(ep,datetime.now(timezone.utc).isoformat()))
    manifest={'sources':[{'tmdbId':n,'expectedSeasons':[1] if n==229192 else [2], 'receivedSeasons':[1] if n==229192 else [2],'groupsComplete':True,'expectedEpisodeCounts':{'1':1} if n==229192 else {'2':1},'receivedEpisodeCounts':{'1':1} if n==229192 else {'2':1}} for n in (229192,987654)],'continuousComplete':True,'seasonalComplete':True}
    snap=identities.publish(series,0,[IndexEntry('continuous',1,54,ep),IndexEntry('seasonal',2,1,ep)],manifest=manifest,fetched_at=datetime.now(timezone.utc).isoformat())
    conn.commit()
    context = engine._capture_delivery_context(requested, 2, 1)
    task,_ = engine.store.create_task(requested, 2, 1)
    return conn,engine,task,context,primary,ep,snap


def test_creation_freezes_a_verified_identity_even_without_legacy_flags(bound):
    conn,engine,task,context,naming,ep,snap=bound
    assert engine._asset_delivery_context(task).episode_identity_id == ep
    conn.execute('BEGIN IMMEDIATE')
    assert freeze_episode_context(conn,context,ep,snap,output_naming=naming,quality_policy={}).schema == 2
    conn.rollback()
    assert engine.store.get_task(task['id'])['delivery_context_json'] == task['delivery_context_json']


def test_cross_subscription_audit_uses_current_identity_and_frozen_scope(bound, tmp_path, capsys):
    from tools.episode_identity_audit import main

    conn, engine, alias_task, _context, primary, *_ = bound
    engine.store.create_task(primary, 1, 54)
    upgraded = {**primary, 'id': 'higher-quality', 'season': 1, 'resolution': '2160p'}
    engine.subscription_repo.add(upgraded)
    engine.store.create_task(upgraded, 1, 54)
    snapshot = tmp_path / 'audit.sqlite'

    def audit():
        with closing(sqlite3.connect(snapshot)) as copy:
            conn.backup(copy)
        before = snapshot.read_bytes()
        assert main([str(snapshot), '--active-demand']) == 0
        assert snapshot.read_bytes() == before
        return json.loads(capsys.readouterr().out)

    report = audit()
    assert report['active_task_count'] == 3
    assert report['counts_by_status'] == {'verified_identity_and_scope': 3}
    assert report['cross_subscription_group_count'] == 1
    assert report['overlap_candidates'] == [{
        'scope': 'scope-1',
        'task_count': 2,
        'subscription_count': 2,
        'reservation_count': 0,
        'bound_or_progressed_task_count': 0,
        'explicit_version': False,
    }]
    assert alias_task['id'] not in json.dumps(report)

    with conn:
        conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=987654")
    report = audit()
    assert report['counts_by_status'] == {'unverified_identity_or_scope': 1, 'verified_identity_and_scope': 2}
    assert report['cross_subscription_group_count'] == 0
    assert conn.execute('SELECT COUNT(*) FROM delivery_transfer_submit_guard').fetchone()[0] == 0


def capture(bound):
    conn,_engine,_task,context,naming,ep,snap=bound
    conn.execute('BEGIN IMMEDIATE')
    result=freeze_episode_context(conn,context,ep,snap,output_naming=naming,quality_policy={'resolution':'2160p'})
    conn.commit();return result


def test_v2_uses_primary_native_output_and_preserves_request_identity(bound):
    conn,engine,task,_context,_naming,_ep,_snap=bound;v2=capture(bound)
    assert v2.schema==2 and v2.tmdb_id==987654 and (v2.season,v2.episode)==(2,1)
    assert (v2.output_tmdb_id,v2.output_season,v2.output_episode)==(229192,1,54)
    assert v2.transfer_target_dir=='/incoming/沧元图 (2023) {tmdb-229192}'
    projected=output_task_projection(task,v2)
    assert (projected['tmdb_id'],projected['season'],projected['episode'])==(229192,1,54)
    assert (task['tmdb_id'],task['season'],task['episode'])==(987654,2,1)
    stored=engine.store.set_fields(task['id'],delivery_context_json=v2.serialize())
    from app.config import AppPaths
    assert validate_delivery_context(conn,engine.config,engine.drive_repo.fetch_all(),stored,signing_key_path=AppPaths.STRM_KEY)==v2
    assert engine._asset_delivery_context(stored) == v2
    assert 'test-private-cookie' not in v2.serialize()


def test_v2_rejects_missing_binding_or_changed_native_output(bound):
    conn,engine,task,*_=bound;v2=capture(bound)
    task=engine.store.set_fields(task['id'],delivery_context_json=v2.serialize())
    with conn:conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=229192")
    with pytest.raises(DeliveryContextError,match='delivery_episode_mapping_changed'):
        engine._asset_delivery_context(task)


def test_v2_refuses_injected_export_fields_and_invalid_policy_hash(bound):
    _conn,engine,task,*_=bound;v2=capture(bound);value=asdict(v2)
    value['quality_policy_sha256']='not-a-digest'
    with pytest.raises(DeliveryContextError,match='delivery_context_invalid'):
        engine._asset_delivery_context({**task,'delivery_context_json':json.dumps(value)})


def prepared_permit(bound):
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.contracts.episode_identity import SourceClaim
    from app.application.delivery_reservation import DeliveryReservationService
    from app.episode_store import EpisodeCache
    from app.resource_catalog import ResourceCatalog
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.resolver import source_fingerprint
    conn,engine,task,*_=bound;v2=capture(bound)
    task=engine.store.set_fields(task['id'],delivery_context_json=v2.serialize(),state='pending_transfer')
    EpisodeCache(conn).replace_tmdb_episodes(229192,[{'season':1,'episode':54,'air_date':'2000-01-01'}])
    catalog=ResourceCatalog(conn);resource,origin=catalog.ingest('telegram','沧元图 S02E01','https://115.com/s/identity-v2')
    catalog.bind_resource_to_media(resource,tmdb_id=987654,media_kind='tv',title='沧元图第二季',season=2,episodes=[1],coverage_kind='episode')
    engine.store.replace_candidates(task['id'],[{'id':'identity-candidate','title':'沧元图 S02E01','url':'https://115.com/s/identity-v2','resource_id':resource,'origin_id':origin}])
    task=engine.store.set_fields(task['id'],selected_candidate_id='identity-candidate')
    conn.execute('BEGIN IMMEDIATE')
    conn.execute("UPDATE resource_candidate SET selected=1 WHERE id='identity-candidate'")
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(v2.episode_identity_id,)).fetchone()[0]
    claim=SourceClaim(series,origin,source_fingerprint(conn,origin),(1,),2,'seasonal')
    proof=EpisodeResolver(conn).resolve(claim)
    EpisodeIdentityStore(conn).record_resolution(proof,confirmed_by='user');conn.commit()
    service=DeliveryReservationService(conn)
    reserved=service.reserve(ReservationRequest(task['id'],v2.root_id,v2.binding_version,v2.drive_id,'tv',task['tmdb_id'],2,1,resource_share_hash('https://115.com/s/identity-v2')))
    transfer=engine.store.find_or_create_transfer(task['id'],'https://115.com/s/identity-v2',v2.drive_id,v2.transfer_target_dir)
    service.bind_transfer(reserved.reservation.id,task['id'],transfer['id'])
    return conn,service,task,reserved.reservation.id,proof


def test_v2_without_durable_identity_proof_cannot_consume_submit_permit(bound):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError
    conn,service,task,reservation,_proof=prepared_permit(bound)
    with pytest.raises(DeliveryReservationError,match='identity_submit_proof_missing'):
        service.authorize_submit(reservation,task['id'],'worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==0
    assert service.get(reservation).submit_attempt_count==0


def test_identity_validation_and_one_shot_permit_share_transaction_and_restart(bound):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationService
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE');attach_identity_proof(conn,reservation,task['id'],proof);conn.commit()
    result=service.authorize_submit(reservation,task['id'],'worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    assert result.action=='submit_once'
    restarted=DeliveryReservationService(conn)
    assert restarted.authorize_submit(reservation,task['id'],'worker-next',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2)).action=='recover_required'
    assert restarted.get(reservation).submit_attempt_count==1
    restarted.assert_submit_active(reservation,task['id'])


def test_candidate_link_must_match_the_proven_resource_before_permission(bound):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        attach_identity_proof(conn,reservation,task['id'],proof)
        conn.execute("UPDATE resource_candidate SET url='https://115.com/s/unrelated' WHERE task_id=?",(task['id'],))
    with pytest.raises(DeliveryReservationError,match='identity_submit_request_changed'):
        service.authorize_submit(reservation,task['id'],'worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    assert service.get(reservation).submit_attempt_count==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_transfer_submission').fetchone()[0]==0


@pytest.mark.parametrize('change', ['selected_file_ids_json', 'target_dir', 'url', 'lease_until'])
def test_consumed_request_cannot_drift_or_submit_after_lease_expiry(bound,change):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    transfer=service.get(reservation).transfer_job_id
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        attach_identity_proof(conn,reservation,task['id'],proof)
        conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?', ('["source-file"]',transfer))
    deadline=datetime.now(timezone.utc)+timedelta(minutes=2)
    assert service.authorize_submit(reservation,task['id'],'worker',lease_until=deadline).action=='submit_once'
    request=service.assert_submit_active(reservation,task['id'])
    assert request.selected_file_ids==('source-file',)
    assert request.url=='https://115.com/s/identity-v2'
    assert request.target_dir==json.loads(task['delivery_context_json'])['transfer_target_dir']
    with conn:
        if change=='lease_until':
            conn.execute('UPDATE delivery_reservation SET lease_until=? WHERE id=?',((deadline-timedelta(minutes=3)).isoformat(),reservation))
        else:
            values={'selected_file_ids_json':'[]','target_dir':'/elsewhere','url':'https://115cdn.com/s/identity-v2'}
            conn.execute(f'UPDATE transfer_job SET {change}=? WHERE id=?',(values[change],transfer))
    with pytest.raises(DeliveryReservationError,match='reconciliation_required' if change=='lease_until' else 'identity_submit_request_changed'):
        service.assert_submit_active(reservation,task['id'])
    assert service.authorize_submit(reservation,task['id'],'restart',lease_until=deadline).action=='recover_required'
    assert conn.execute('SELECT count(*) FROM episode_transfer_submission').fetchone()[0]==1


@pytest.mark.parametrize(('previous_files','new_files','allowed'), [
    ((), ('b',), False), (('a','b'), ('b','c'), False),
    (('a','b'), (), False), (('a','b'), ('c',), True),
])
def test_acquisition_permit_fences_overlapping_files_across_output_scopes(bound,previous_files,new_files,allowed):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.services.episode_identity.permit import attach_identity_proof

    conn,service,first,reservation,proof=prepared_permit(bound)
    _,engine,_,_,primary,episode,snapshot=bound
    first_transfer=service.get(reservation).transfer_job_id
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        attach_identity_proof(conn,reservation,first['id'],proof)
        conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',(json.dumps(previous_files),first_transfer))
    deadline=datetime.now(timezone.utc)+timedelta(minutes=2)
    service.authorize_submit(reservation,first['id'],'first-worker',lease_until=deadline)

    second,_=engine.store.create_task(primary,1,54)
    naming=engine._capture_delivery_context(primary,1,54)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        context=replace(freeze_episode_context(conn,naming,episode,snapshot,output_naming=primary,quality_policy={}),
                        transfer_target_dir='/incoming/new-scope')
        EpisodeIdentityStore(conn).bind_task(second['id'],episode,snapshot)
        conn.execute("UPDATE pipeline_task SET state='pending_transfer',delivery_context_json=? WHERE id=?",
                     (context.serialize(),second['id']))
    original=engine.store.selected_candidate(first['id'])
    engine.store.replace_candidates(second['id'],[{**original,'id':'second-output-candidate'}])
    with conn:
        conn.execute("UPDATE resource_candidate SET selected=1 WHERE id='second-output-candidate'")
        conn.execute("UPDATE pipeline_task SET selected_candidate_id='second-output-candidate' WHERE id=?",(second['id'],))
    url=original['transfer_url']
    decision=service.reserve(ReservationRequest(second['id'],context.root_id,context.binding_version,context.drive_id,
        'tv',229192,1,54,resource_share_hash(url)),identity_proof=proof)
    transfer=engine.store.find_or_create_transfer(second['id'],url,context.drive_id,context.transfer_target_dir)
    with conn:
        conn.execute('UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?',(json.dumps(new_files),transfer['id']))
    identifier=decision.reservation.id
    service.bind_transfer(identifier,second['id'],transfer['id'])
    if allowed:
        assert service.authorize_submit(identifier,second['id'],'second-worker',lease_until=deadline).action=='submit_once'
    else:
        with pytest.raises(DeliveryReservationError,match='identity_prior_acquisition_requires_reconciliation'):
            service.authorize_submit(identifier,second['id'],'second-worker',lease_until=deadline)
        assert service.get(identifier).submit_attempt_count==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==(2 if allowed else 1)


def test_changed_source_cannot_consume_permit_or_reset_existing_authorization(bound):
    from datetime import timedelta
    from app.application.delivery_reservation import DeliveryReservationError
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE');attach_identity_proof(conn,reservation,task['id'],proof);conn.commit()
    with conn:conn.execute("UPDATE resource_origin SET title=title||' changed' WHERE id=?",(proof.claim.origin_id,))
    with pytest.raises(DeliveryReservationError,match='identity_evidence_changed'):
        service.authorize_submit(reservation,task['id'],'worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    assert service.get(reservation).submit_attempt_count==0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==0


def test_forged_claim_cannot_use_an_unchanged_source_to_authorize_another_episode(bound):
    from dataclasses import replace
    from app.contracts.episode_identity import EpisodeIdentityError
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.permit import attach_identity_proof
    conn,_service,task,reservation,proof=prepared_permit(bound)
    # Same source hash, false coordinate: slot 54 is native primary, not S02E01.
    conn.execute('BEGIN IMMEDIATE')
    forged=EpisodeResolver(conn).resolve(replace(proof.claim,season=1,episodes=(54,),mode='native'))
    EpisodeIdentityStore(conn).record_resolution(forged,confirmed_by='user')
    with pytest.raises(EpisodeIdentityError,match='identity_source_claim_changed'):
        attach_identity_proof(conn,reservation,task['id'],forged)
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_reservation_proof').fetchone()[0]==0


def test_missing_index_row_cannot_be_published_as_a_complete_scheme(bound):
    from app.contracts.episode_identity import EpisodeIdentityError
    conn,_engine,_task,_ctx,_naming,ep,snap=bound
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(ep,)).fetchone()[0]
    manifest=json.loads(conn.execute('SELECT manifest_json FROM episode_index_snapshot WHERE id=?',(snap,)).fetchone()[0])
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='completeness_mismatch'):
        EpisodeIdentityStore(conn).publish(series,1,[IndexEntry('continuous',1,54,ep)],manifest=manifest,fetched_at=datetime.now(timezone.utc).isoformat())
    conn.rollback()


def test_same_episode_cannot_get_two_identity_delivery_slots_under_alias_tmdb(bound):
    import sqlite3
    from app.application.delivery_reservation import DeliveryReservationService
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE');attach_identity_proof(conn,reservation,task['id'],proof);conn.commit()
    _c,engine,_task,_ctx,naming,ep,snap=bound
    primary=engine.subscription_repo.get('primary-series') if hasattr(engine.subscription_repo,'get') else naming
    second,_=engine.store.create_task(primary,1,54)
    conn.execute('BEGIN IMMEDIATE');EpisodeIdentityStore(conn).bind_task(second['id'],ep,snap);conn.commit()
    other=(conn,engine,second,engine._capture_delivery_context(primary,1,54),naming,ep,snap);v2=capture(other)
    engine.store.set_fields(second['id'],delivery_context_json=v2.serialize(),state='pending_transfer')
    original=conn.execute('SELECT resource_id,origin_id FROM resource_candidate WHERE id=?',('identity-candidate',)).fetchone()
    engine.store.replace_candidates(second['id'],[{'id':'primary-candidate','title':'沧元图 S02E01','url':'https://115.com/s/identity-v2',**dict(original)}])
    engine.store.set_fields(second['id'],selected_candidate_id='primary-candidate')
    duplicate=DeliveryReservationService(conn).reserve(ReservationRequest(second['id'],v2.root_id,v2.binding_version,v2.drive_id,'tv',229192,1,54,resource_share_hash('https://115.com/s/identity-v2')))
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError):attach_identity_proof(conn,duplicate.reservation.id,second['id'],proof)
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_reservation_binding').fetchone()[0]==1
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==0


def test_native_alias_namespace_is_not_confused_with_primary_numbering(bound):
    from app.contracts.episode_identity import SourceClaim, ResolutionStatus
    from app.resource_catalog import ResourceCatalog
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.resolver import source_fingerprint
    conn,_engine,_task,_ctx,_naming,ep,_snap=bound
    _resource,origin=ResourceCatalog(conn).ingest('telegram','沧元图 S02E01','https://115.com/s/namespace-proof')
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(ep,)).fetchone()[0]
    conn.execute('BEGIN')
    claim=SourceClaim(series,origin,source_fingerprint(conn,origin),(1,),2,'native',source_tmdb_id=987654)
    result=EpisodeResolver(conn).resolve(claim)
    assert result.status==ResolutionStatus.RESOLVED and result.targets==(ep,)
    assert result.matches[0].output.tmdb_id==229192
    from dataclasses import replace
    assert EpisodeResolver(conn).resolve(replace(claim,source_tmdb_id=111)).reason=='native_namespace_not_confirmed'
    conn.rollback()


def test_reconfirming_equivalent_new_snapshot_does_not_invalidate_frozen_permit(bound):
    from datetime import timedelta
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE');attach_identity_proof(conn,reservation,task['id'],proof);conn.commit()
    snap=conn.execute('SELECT * FROM episode_index_snapshot WHERE id=?',(proof.snapshot_id,)).fetchone()
    rows=conn.execute('SELECT * FROM episode_index_entry WHERE snapshot_id=?',(proof.snapshot_id,)).fetchall()
    conn.execute('BEGIN IMMEDIATE')
    identities=EpisodeIdentityStore(conn)
    identities.publish(proof.claim.series_id,proof.revision,[IndexEntry(r['scheme'],r['season'],r['episode'],r['episode_id']) for r in rows],manifest=json.loads(snap['manifest_json']),fetched_at=datetime.now(timezone.utc).isoformat())
    fresh=EpisodeResolver(conn).resolve(proof.claim)
    assert fresh.snapshot_id!=proof.snapshot_id and fresh.dependency_sha256==proof.dependency_sha256
    identities.record_resolution(fresh,confirmed_by='user');conn.commit()
    assert service.authorize_submit(reservation,task['id'],'worker',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2)).action=='submit_once'


@pytest.mark.parametrize('air_date',[None,'2100-01-01'])
def test_latest_provider_schedule_overrides_stale_legacy_due_cache_before_permit(bound,air_date):
    from app.contracts.episode_identity import EpisodeIdentityError, utc_stamp
    from app.contracts.episode_metadata import ProviderEpisode, ProviderGroup, ProviderSeason, ProviderSegment, ProviderSnapshot
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.permit import attach_identity_proof
    conn,service,task,reservation,proof=prepared_permit(bound)
    episode=ProviderEpisode(1054,NativeCoordinate(229192,1,54),'第 54 集',air_date)
    group=ProviderGroup('split',7,1,1,(ProviderSegment('part-two',1,(
        ProviderEpisode(1054,episode.native,episode.title,air_date,0),)),),utc_stamp(),None)
    value=ProviderSnapshot(229192,utc_stamp(),'沧元图',None,(ProviderSeason(1,1,(episode,),utc_stamp(),None),),(group,),None)
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(value,expected_revision=0)
    publish_observations(conn,229192)
    fresh=EpisodeResolver(conn).resolve(proof.claim)
    assert fresh.status == 'resolved' and fresh.dependency_sha256 == proof.dependency_sha256
    EpisodeIdentityStore(conn).record_resolution(fresh,confirmed_by='user')
    with pytest.raises(EpisodeIdentityError,match='identity_episode_not_due'):
        attach_identity_proof(conn,reservation,task['id'],fresh)
    conn.commit()
    assert service.get(reservation).submit_attempt_count == 0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0] == 0


def test_deep_gap_search_rotates_cross_season_and_continuous_queries(bound, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.job_center import JobCenter
    from app.services.episode_gaps import Evidence

    conn, engine, task, *_ = bound
    engine.config.pansouAPIAddress = "https://pansou.invalid"
    jobs = JobCenter(conn, engine, SimpleNamespace()).gap_jobs
    search = AsyncMock(return_value=Evidence("PanSou", "", "", 0, "已检索"))
    monkeypatch.setattr(jobs, "pansou", search)
    sub = engine.subscription_repo.get(task["subscription_id"])
    for attempt, suffix in enumerate(("总第54集", "S02E01")):
        asyncio.run(jobs.discover({"mode": "deep"}, sub, {**task, "gap_attempts": attempt}, True))
        assert search.await_args.args[1].endswith(suffix)
    assert not conn.in_transaction

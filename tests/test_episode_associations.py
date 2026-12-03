"""Explicit association and withdrawal preserve native facts and stable IDs."""
from dataclasses import replace
import json
import sqlite3
import subprocess
import sys
from uuid import uuid4

import pytest

from app.contracts.episode_identity import CoordinateQuery,EpisodeIdentityError,NativeCoordinate,ResolutionStatus,utc_stamp
from app.contracts.episode_metadata import ProviderEpisode,ProviderSeason,ProviderSnapshot
from app.services.episode_identity import EpisodeIdentityStore,EpisodeResolver
from app.services.episode_identity.associations import EpisodePair,associate_series,canonical_episode,withdraw_association
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from test_episode_provider_publication import published as published
from test_episode_identity_context import bound as bound
from test_pipeline_delivery_context import delivery as delivery


def add_secondary(conn, *, identifier=987654,provider=11001,count=1,season=2):
    episodes=tuple(ProviderEpisode(provider+n,NativeCoordinate(identifier,season,n+1),'同名占位','2020-01-01') for n in range(count))
    value=ProviderSnapshot(identifier,utc_stamp(),'沧元图','2020-01-01',
        (ProviderSeason(season,count,episodes,utc_stamp(),None),),(),None)
    head=conn.execute('SELECT revision FROM episode_provider_head WHERE tmdb_id=?',(identifier,)).fetchone()
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(value,expected_revision=head['revision'] if head else 0)
    publish_observations(conn,identifier);conn.commit()
    return value


def command(conn,pairs=(), *, primary=229192,secondary=987654,identifier=None):
    def revision(tmdb):
        return conn.execute('SELECT s.revision FROM episode_series s JOIN episode_external_series e ON e.series_id=s.id WHERE e.tmdb_id=?',(tmdb,)).fetchone()[0]
    return dict(command_id=identifier or str(uuid4()),primary_tmdb_id=primary,secondary_tmdb_id=secondary,
        expected_primary_revision=revision(primary),expected_secondary_revision=revision(secondary),pairs=pairs)


def alias(conn,tmdb,season,episode):
    return dict(conn.execute('SELECT * FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=?',(tmdb,season,episode)).fetchone())


def test_explicit_primary_and_finite_pair_do_not_delete_old_identity_or_extrapolate(published):
    conn,primary,_,_=published
    add_secondary(conn,count=2)
    first=alias(conn,987654,2,1);second=alias(conn,987654,2,2);target=alias(conn,229192,1,54)
    requested=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    count=conn.execute('SELECT count(*) FROM episode_identity').fetchone()[0]
    conn.execute('BEGIN IMMEDIATE');result=associate_series(conn,**requested);conn.commit()
    assert result['state']=='active'
    assert conn.execute('SELECT count(*) FROM episode_identity').fetchone()[0]==count
    assert conn.execute('SELECT primary_tmdb_id FROM episode_series WHERE id=?',(primary,)).fetchone()[0]==229192
    assert alias(conn,987654,2,1)['episode_id']==target['episode_id']
    assert canonical_episode(conn,first['episode_id'])==target['episode_id']
    assert EpisodeIdentityStore(conn).output(first['episode_id'])==NativeCoordinate(229192,1,54)
    assert alias(conn,987654,2,2)['episode_id']==second['episode_id']
    assert EpisodeIdentityStore(conn).output(second['episode_id']) is None
    conn.execute('BEGIN')
    assert EpisodeResolver(conn).resolve_coordinates(CoordinateQuery(primary,(1,),2,'native',987654)).matches[0].output==NativeCoordinate(229192,1,54)
    assert EpisodeResolver(conn).resolve_coordinates(CoordinateQuery(primary,(2,),2,'native',987654)).status==ResolutionStatus.CONFLICT
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE');assert associate_series(conn,**requested)['idempotent'];conn.commit()


def test_similar_title_date_and_episode_counts_do_not_create_episode_pairs(published):
    conn,_,_,_=published
    add_secondary(conn)
    original=alias(conn,987654,2,1)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**command(conn));conn.commit()
    assert alias(conn,987654,2,1)['episode_id']==original['episode_id']
    assert conn.execute('SELECT count(*) FROM episode_content_redirect').fetchone()[0]==0
    assert EpisodeIdentityStore(conn).output(original['episode_id']) is None


def test_same_provider_identity_requires_work_confirmation_then_can_link_without_guessing(published):
    conn,_,_,_=published
    add_secondary(conn,provider=1054)
    # The global provider match must not silently merge two primary works.
    assert conn.execute('SELECT count(*) FROM episode_external_series').fetchone()[0]==2
    assert conn.execute('SELECT 1 FROM episode_external_alias WHERE tmdb_id=987654').fetchone() is None
    requested=command(conn)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**requested);conn.commit()
    assert alias(conn,987654,2,1)['episode_id']==alias(conn,229192,1,54)['episode_id']
    assert alias(conn,987654,2,1)['evidence_kind']=='external_id'


def test_withdrawal_restores_namespace_without_erasing_intervening_native_episodes(published):
    conn,_,_,_=published
    value=add_secondary(conn)
    old=alias(conn,987654,2,1)
    requested=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**requested);conn.commit()
    first=value.seasons[0].episodes[0]
    newer=replace(value,fetched_at=utc_stamp(),seasons=(ProviderSeason(2,2,(first,replace(first,provider_id=11002,native=NativeCoordinate(987654,2,2))),utc_stamp(),None),))
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(newer,expected_revision=1);publish_observations(conn,987654);conn.commit()
    added=alias(conn,987654,2,2)['episode_id']
    conn.execute('BEGIN IMMEDIATE');result=withdraw_association(conn,requested['command_id'],expected_revision=1);conn.commit()
    assert result['state']=='withdrawn' and result['revision']==2
    assert alias(conn,987654,2,1)['episode_id']==old['episode_id']
    assert alias(conn,987654,2,2)['episode_id']==added
    assert canonical_episode(conn,old['episode_id'])==old['episode_id']
    assert EpisodeIdentityStore(conn).output(added)==NativeCoordinate(987654,2,2)
    assert conn.execute('SELECT state FROM episode_series_association').fetchone()[0]=='withdrawn'
    assert conn.execute('SELECT count(*) FROM episode_identity_event WHERE kind IN(\'series_associated\',\'series_association_withdrawn\')').fetchone()[0]==2


def test_stale_revision_or_changed_alias_cannot_silently_merge_or_restore(published):
    conn,_,_,_=published
    add_secondary(conn)
    requested=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='revision_conflict'):
        associate_series(conn,**{**requested,'expected_primary_revision':999})
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0
    result=associate_series(conn,**requested);conn.commit()
    with conn:conn.execute('UPDATE episode_external_alias SET episode_id=? WHERE tmdb_id=987654',(alias(conn,229192,1,66)['episode_id'],))
    before=conn.execute('SELECT applied_json FROM episode_series_association').fetchone()[0]
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='alias_changed'):withdraw_association(conn,result['id'],expected_revision=1)
    assert conn.execute('SELECT state FROM episode_series_association').fetchone()[0]=='active'
    assert conn.execute('SELECT applied_json FROM episode_series_association').fetchone()[0]==before
    conn.rollback()


@pytest.mark.parametrize('pairs',[
    [EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54)),EpisodePair(NativeCoordinate(987654,2,2),NativeCoordinate(229192,1,54))],
    [EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,0,1))],
])
def test_clips_or_many_to_one_pairs_remain_separate_content(published,pairs):
    conn,_,_,_=published
    add_secondary(conn,count=2)
    before=[alias(conn,987654,2,n) for n in (1,2)]
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError):associate_series(conn,**command(conn,pairs))
    assert [alias(conn,987654,2,n) for n in (1,2)]==before
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0
    conn.rollback()


def test_association_failure_rolls_back_membership_aliases_redirect_and_audit_together(published):
    conn,_,_,_=published
    add_secondary(conn)
    before=conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=987654').fetchone()[0]
    original=alias(conn,987654,2,1)
    with conn:conn.execute("CREATE TRIGGER reject_relation BEFORE INSERT ON episode_content_redirect BEGIN SELECT RAISE(ABORT,'relation-failed'); END")
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError,match='relation-failed'):
        associate_series(conn,**command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))]))
    assert conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=987654').fetchone()[0]==before
    assert alias(conn,987654,2,1)==original
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_content_redirect').fetchone()[0]==0
    conn.rollback()


def test_dependent_relation_must_be_reviewed_before_withdrawal(published):
    conn,_,_,_=published
    add_secondary(conn)
    first=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**first);conn.commit()
    add_secondary(conn,identifier=777777,provider=77001)
    second=command(conn,[EpisodePair(NativeCoordinate(777777,2,1),NativeCoordinate(987654,2,1))],secondary=777777)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**second);conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='has_dependents'):withdraw_association(conn,first['command_id'],expected_revision=1)
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE');withdraw_association(conn,second['command_id'],expected_revision=1);conn.commit()
    conn.execute('BEGIN IMMEDIATE');withdraw_association(conn,first['command_id'],expected_revision=1);conn.commit()
    assert conn.execute("SELECT count(*) FROM episode_series_association WHERE state='active'").fetchone()[0]==0


@pytest.mark.parametrize("effect", ["file", "receive_id"])
def test_only_affected_v2_tasks_are_rematched_or_held_and_v1_envelopes_stay_frozen(bound,monkeypatch,effect):
    from test_episode_task_creation import enable
    conn,engine,old,subscription,_=enable(bound,monkeypatch)
    conn.execute('BEGIN')
    main=EpisodeMetadataStore(conn).current(229192)[1]
    conn.rollback()
    one=main.seasons[0].episodes[0]
    newer=replace(main,fetched_at=utc_stamp(),seasons=(ProviderSeason(1,2,
        (one,replace(one,provider_id=1066,native=NativeCoordinate(229192,1,66))),utc_stamp(),None),))
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(newer,expected_revision=1);publish_observations(conn,229192);conn.commit()
    with conn:conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?",(old['id'],))
    unaffected,_=engine.store.create_task(subscription,2,1)
    add_secondary(conn,identifier=777777,provider=77001,count=2,season=1)
    secondary=conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=777777').fetchone()[0]
    snapshot=conn.execute('SELECT active_snapshot_id FROM episode_series WHERE id=?',(secondary,)).fetchone()[0]
    with conn:conn.execute("INSERT INTO episode_execution_scope VALUES(?,'enabled',1,?,?)",(secondary,snapshot,utc_stamp()))
    sub={'id':'third-sub','title':'另一个 TMDB 编排','kind':'tv','tmdb_id':777777,'enabled':True}
    engine.subscription_repo.add(sub)
    pending,_=engine.store.create_task(sub,1,1)
    side_effect,_=engine.store.create_task(sub,1,2)
    if effect == "file":
        side_effect=engine.store.set_fields(side_effect['id'],cloud_file_id='already-selected-provider-file')
    else:
        transfer = engine.store.find_or_create_transfer(side_effect["id"], "https://115.com/s/fake", "drive-a", "/test")
        engine.store.update_transfer(transfer["id"], provider_receive_id="already-accepted")
        side_effect = engine.store.set_fields(side_effect["id"], transfer_job_id=transfer["id"])
    before={task['id']:task['delivery_context_json'] for task in (unaffected,pending,side_effect,old)}
    original_ids=conn.execute('SELECT count(*) FROM episode_identity').fetchone()[0]
    request=command(conn,[EpisodePair(NativeCoordinate(777777,1,1),NativeCoordinate(229192,1,54)),
                          EpisodePair(NativeCoordinate(777777,1,2),NativeCoordinate(229192,1,66))],secondary=777777)
    conn.execute('BEGIN IMMEDIATE');result=associate_series(conn,**request);conn.commit()
    assert result['held']==1 and result['rematch']==1 and result['unchanged']==1
    assert engine.store.get_task(pending['id'])['state']=='cancelled'
    assert engine.store.get_task(side_effect['id'])['delivery_hold_reason']=='identity_mapping_changed'
    assert engine.store.get_task(unaffected['id'])['state']=='pending_search'
    assert not engine.store.get_task(unaffected['id'])['delivery_hold_reason']
    assert conn.execute('SELECT count(*) FROM episode_identity').fetchone()[0]==original_ids
    assert conn.execute('SELECT count(*) FROM episode_mapping_rematch').fetchone()[0]==1
    assert all(engine.store.get_task(identifier)['delivery_context_json']==value for identifier,value in before.items())
    assert json.loads(before[old['id']])['schema']==1
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==0

    # Normal demand reconciliation can still run with V2 execution disabled.
    # A pending rematch must not quietly create an unbound V1 task.
    from app.application.pipeline_delivery_context import DeliveryContextError
    from app.services import episode_identity
    monkeypatch.setattr(episode_identity, "EXECUTION_SUPPORTED", False)
    with pytest.raises(DeliveryContextError, match="episode_output_not_ready"):
        engine.store.create_task(sub, 1, 1)
    monkeypatch.setattr(episode_identity, "EXECUTION_SUPPORTED", True)
    with pytest.raises(DeliveryContextError, match="episode_output_not_ready"):
        engine.store.create_task(sub, 1, 1)  # association still preparing
    series = conn.execute("SELECT series_id FROM episode_external_series WHERE tmdb_id=777777").fetchone()[0]
    with conn:
        conn.execute("""UPDATE episode_execution_scope SET state='enabled',
            enabled_snapshot_id=(SELECT active_snapshot_id FROM episode_series WHERE id=?) WHERE series_id=?""",
            (series, series))
    with conn:
        conn.execute("UPDATE subscription SET enabled=0 WHERE id=?", (sub["id"],))
    with pytest.raises(DeliveryContextError, match="episode_output_not_ready"):
        engine.store.create_task(sub, 1, 1)
    with conn:
        conn.execute("UPDATE subscription SET enabled=1 WHERE id=?", (sub["id"],))
    from test_episode_inventory_projection import _scan
    from app.services.episode_identity.inventory_backfill import backfill_inventory_page
    library = engine.snapshots.local_reader()
    scan = _scan(conn, library)
    backfill_inventory_page(conn, library.root_id, scan, checkpoint=lambda: None)
    conn.execute("BEGIN IMMEDIATE")
    replacement, created = engine.store.create_task(sub, 1, 1)
    assert created and json.loads(replacement["delivery_context_json"])["output_episode"] == 54
    assert conn.execute("SELECT state FROM episode_mapping_rematch WHERE task_id=?", (pending["id"],)).fetchone()[0] == "queued"
    conn.rollback()
    with pytest.raises(KeyError):
        engine.store.get_task(replacement["id"])
    assert conn.execute("SELECT state FROM episode_mapping_rematch WHERE task_id=?", (pending["id"],)).fetchone()[0] == "pending"
    replacement, created = engine.store.create_task(sub, 1, 1)
    same, again = engine.store.create_task(sub, 1, 1)
    assert created and not again and same["id"] == replacement["id"]
    assert engine.store.get_task(pending["id"])["delivery_context_json"] == before[pending["id"]]
    assert engine.store.get_task(side_effect["id"])["delivery_hold_reason"] == "identity_mapping_changed"
    assert conn.execute("SELECT count(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0


@pytest.mark.parametrize('commit',[False,True])
def test_process_exit_leaves_an_entire_association_generation_and_retry_is_idempotent(published,commit):
    conn,_,_,_=published
    add_secondary(conn)
    original=alias(conn,987654,2,1)
    target=alias(conn,229192,1,54)
    request=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    path=conn.execute('PRAGMA database_list').fetchone()[2]
    script='''import os,sqlite3,sys
from app.contracts.episode_identity import NativeCoordinate
from app.services.episode_identity.associations import EpisodePair,associate_series
conn=sqlite3.connect(sys.argv[1]);conn.row_factory=sqlite3.Row;conn.execute('PRAGMA foreign_keys=ON')
conn.execute('BEGIN IMMEDIATE')
associate_series(conn,command_id=sys.argv[2],primary_tmdb_id=229192,secondary_tmdb_id=987654,
    expected_primary_revision=int(sys.argv[3]),expected_secondary_revision=int(sys.argv[4]),
    pairs=[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
if sys.argv[5]=='commit':conn.commit()
os._exit(23)
'''
    result=subprocess.run([sys.executable,'-c',script,path,request['command_id'],str(request['expected_primary_revision']),
        str(request['expected_secondary_revision']),'commit' if commit else 'rollback'],capture_output=True,text=True)
    assert result.returncode==23,result.stderr
    assert conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
    assert alias(conn,987654,2,1)['episode_id']==(target if commit else original)['episode_id']
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==int(commit)
    conn.execute('BEGIN IMMEDIATE');recovered=associate_series(conn,**request);conn.commit()
    assert recovered['idempotent']==commit
    assert alias(conn,987654,2,1)['episode_id']==target['episode_id']


def test_late_provider_alias_still_records_a_dependency_on_the_actual_parent(published):
    conn,_,_,_=published
    add_secondary(conn)
    first=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**first);conn.commit()
    # This raw provider ID belongs to the second TMDB namespace, rather than
    # the primary native episode ID. The only link to the primary is `first`.
    add_secondary(conn,identifier=777777,provider=11001)
    second=command(conn,secondary=777777)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**second);conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='has_dependents'):
        withdraw_association(conn,first['command_id'],expected_revision=1)
    conn.rollback()
    applied=json.loads(conn.execute('SELECT applied_json FROM episode_series_association WHERE id=?',(second['command_id'],)).fetchone()[0])
    assert applied['dependsOnTmdbIds']==[987654]

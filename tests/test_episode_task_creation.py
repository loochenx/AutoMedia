"""V2 creation is atomic and never changes an existing V1 envelope."""
from dataclasses import replace
import json
import sqlite3

import pytest

from app.application.pipeline_delivery_context import DeliveryContextError
from app.contracts.episode_identity import NativeCoordinate,utc_stamp
from app.contracts.episode_metadata import ProviderEpisode,ProviderSeason,ProviderSnapshot
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from test_episode_identity_context import bound as bound
from test_pipeline_delivery_context import delivery as delivery


def enable(bound,monkeypatch):
    from app.services import episode_identity
    monkeypatch.setattr(episode_identity,'EXECUTION_SUPPORTED',True)
    conn,engine,old,_,primary,ep,_=bound
    native=ProviderEpisode(1054,NativeCoordinate(229192,1,54),'第 54 集','2000-01-01')
    alternate=replace(native,provider_id=11054,native=NativeCoordinate(987654,2,1))
    conn.execute('BEGIN IMMEDIATE')
    for coordinate,item,title in ((native.native,native,'沧元图'),(alternate.native,alternate,'沧元图第二季')):
        EpisodeMetadataStore(conn).save(ProviderSnapshot(coordinate.tmdb_id,utc_stamp(),title,'2023-06-22',
            (ProviderSeason(coordinate.season,1,(item,),utc_stamp(),None),),(),None),expected_revision=0)
    snapshot=publish_observations(conn,229192)
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(ep,)).fetchone()[0]
    conn.execute("INSERT INTO episode_execution_scope VALUES(?,'enabled',1,?,?)",(series,snapshot,utc_stamp()))
    conn.execute('UPDATE episode_identity_runtime SET execution_enabled=1')
    conn.commit()
    sub=next(row for row in engine.subscription_repo.fetch_all() if row['id']==old['subscription_id'])
    return conn,engine,old,sub,series


def test_new_task_binding_and_native_envelope_commit_atomically(bound,monkeypatch):
    conn,engine,old,subscription,_=enable(bound,monkeypatch)
    original=old['delivery_context_json']
    existing,created=engine.store.create_task(subscription,2,1)
    assert not created and existing['delivery_context_json']==original
    with conn:conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?",(old['id'],))
    task,created=engine.store.create_task(subscription,2,1)
    context=json.loads(task['delivery_context_json'])
    assert created and context['schema']==2
    assert (task['tmdb_id'],task['season'],task['episode'])==(987654,2,1)
    assert (context['output_tmdb_id'],context['output_season'],context['output_episode'])==(229192,1,54)
    assert json.loads(context['naming_json'])['title']=='沧元图'
    binding=conn.execute('SELECT * FROM episode_task_binding WHERE task_id=?',(task['id'],)).fetchone()
    assert binding['episode_id']==context['episode_identity_id']
    assert conn.execute('SELECT delivery_context_json FROM pipeline_task WHERE id=?',(old['id'],)).fetchone()[0]==original


@pytest.mark.parametrize('failure',['missing_output','unprepared_work','binding_failure'])
def test_creation_failure_leaves_no_task_binding_or_event(bound,monkeypatch,failure):
    conn,engine,old,subscription,series=enable(bound,monkeypatch)
    with conn:
        conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?",(old['id'],))
        if failure=='missing_output':conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=229192")
        if failure=='unprepared_work':conn.execute("UPDATE episode_execution_scope SET state='preparing' WHERE series_id=?",(series,))
        if failure=='binding_failure':conn.execute("CREATE TRIGGER reject_binding BEFORE INSERT ON episode_task_binding BEGIN SELECT RAISE(ABORT,'binding-failed'); END")
    before=tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('pipeline_task','episode_task_binding','pipeline_event'))
    with pytest.raises((DeliveryContextError,sqlite3.IntegrityError)):
        engine.store.create_task(subscription,2,1)
    after=tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('pipeline_task','episode_task_binding','pipeline_event'))
    assert after==before and not conn.in_transaction


def test_caller_transaction_remains_open_and_can_rollback_all_creation_facts(bound,monkeypatch):
    conn,engine,old,subscription,_=enable(bound,monkeypatch)
    with conn:conn.execute("UPDATE pipeline_task SET state='cancelled' WHERE id=?",(old['id'],))
    conn.execute('BEGIN IMMEDIATE')
    task,_=engine.store.create_task(subscription,2,1)
    assert conn.in_transaction and conn.execute('SELECT 1 FROM episode_task_binding WHERE task_id=?',(task['id'],)).fetchone()
    conn.rollback()
    assert conn.execute('SELECT 1 FROM pipeline_task WHERE id=?',(task['id'],)).fetchone() is None
    assert conn.execute('SELECT 1 FROM episode_task_binding WHERE task_id=?',(task['id'],)).fetchone() is None


def test_unenrolled_work_keeps_legacy_task_creation_when_other_works_use_v2(bound,monkeypatch):
    conn,engine,_old,subscription,_=enable(bound,monkeypatch)
    unrelated={**subscription,'id':'unrelated-tv','tmdb_id':78901,'title':'另一部剧','season':1}
    engine.subscription_repo.add(unrelated)
    task,created=engine.store.create_task(unrelated,1,1)
    assert created and json.loads(task['delivery_context_json'])['schema']==1
    assert conn.execute('SELECT 1 FROM episode_task_binding WHERE task_id=?',(task['id'],)).fetchone() is None

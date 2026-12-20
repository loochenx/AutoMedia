"""Source backfill has a bounded, restartable watermark and no external work."""
import asyncio
from datetime import timedelta

import pytest

from app.job_center.constants import _JobDeferred
from app.job_center.episode_identity_jobs import EpisodeIdentityJobDependencies,EpisodeIdentityJobs
from app.job_center.store import JobStore
from app.pipeline_store import iso,utcnow
from app.resource_catalog import ResourceCatalog
from app.db import SubscriptionRepo
from app.services.episode_identity.source_projection import project_source_page
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import published as published


def bind(conn,title,url):
    catalog=ResourceCatalog(conn)
    resource,origin=catalog.ingest('telegram',title,url)
    catalog.bind_resource_to_media(resource,tmdb_id=229192,media_kind='tv',title='沧元图',season=1,episodes=[100],coverage_kind='episode')
    return origin


def test_bounded_pages_resume_cursor_and_do_not_miss_an_origin_inserted_before_cursor(published,monkeypatch):
    from app.services.episode_identity import source_projection as module
    monkeypatch.setattr(module,'SOURCE_PAGE_SIZE',2)
    conn,series,_,_=published
    origins=[bind(conn,f'沧元图{n}',f'https://115.com/s/projection-{n}') for n in (98,99,100)]
    conn.execute('BEGIN IMMEDIATE');first=project_source_page(conn,series,checkpoint=lambda:None);conn.commit()
    assert first.processed==2 and first.remaining
    state=dict(conn.execute('SELECT * FROM episode_source_projection').fetchone())
    after=state['after_origin_id'];assert after
    later=bind(conn,'沧元图97','https://115.com/s/projection-new')
    # It is deliberately older in key order, but newer in time than the frozen
    # generation, so the next complete pass must find it.
    with conn:conn.execute('UPDATE resource_origin SET id=? WHERE id=?',('00000000-0000-4000-8000-000000000001',later))
    conn.execute('BEGIN IMMEDIATE');second=project_source_page(conn,series,checkpoint=lambda:None);conn.commit()
    assert not second.remaining and second.processed==1
    done=conn.execute('SELECT * FROM episode_source_projection').fetchone()
    assert done['completed_at']==state['started_at']
    conn.execute('BEGIN IMMEDIATE');third=project_source_page(conn,series,checkpoint=lambda:None);conn.commit()
    assert third.processed==1
    assert conn.execute("SELECT count(*) FROM episode_source_statement WHERE origin_id='00000000-0000-4000-8000-000000000001'").fetchone()[0] == 1
    assert all(conn.execute('SELECT 1 FROM episode_source_statement WHERE origin_id=?',(origin,)).fetchone() for origin in origins)


def test_cancelled_page_rolls_back_source_proofs_and_cursor_together(published):
    conn,series,_,_=published
    for n in (98,99,100):bind(conn,f'沧元图{n}',f'https://115.com/s/cancel-{n}')
    conn.execute('BEGIN IMMEDIATE')
    calls=0
    def checkpoint():
        nonlocal calls
        calls+=1
        if calls==3:raise InterruptedError('cancelled')
    with pytest.raises(InterruptedError):project_source_page(conn,series,checkpoint=checkpoint)
    assert conn.execute('SELECT count(*) FROM episode_source_statement').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_source_projection').fetchone()[0]==0
    conn.rollback()


def test_partial_confirmation_survives_background_refresh_without_relabeling_other_rows(published):
    conn,series,_,_=published
    origin=bind(conn,'沧元图S02E01-E02','https://115.com/s/choice-refresh')
    conn.execute('BEGIN IMMEDIATE')
    ids=EpisodeSourceStore(conn).prepare(origin,series)
    EpisodeSourceStore(conn).confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split',episodes=(1,))
    project_source_page(conn,series,checkpoint=lambda:None)
    rows=conn.execute('SELECT * FROM episode_statement_resolution ORDER BY claim_episode').fetchall()
    assert len(rows)==2 and rows[0]['confirmed_by']=='user' and rows[1]['confirmed_by']=='resolver'
    assert EpisodeSourceStore(conn).claim(ids[0],episodes=(1,)).variant_id=='group:split'
    conn.rollback()


def test_job_uses_durable_page_retry_and_dedup_with_terminal_backoff(published,monkeypatch):
    from app.services.episode_identity import source_projection as module
    monkeypatch.setattr(module,'SOURCE_PAGE_SIZE',1)
    conn,series,_,_=published
    for n in (99,100):bind(conn,f'沧元图{n}',f'https://115.com/s/job-{n}')
    jobs=JobStore(conn);handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,None))
    identifier=handler.enqueue_source_projection(series)
    assert handler.enqueue_source_projection(series)==identifier
    with pytest.raises(_JobDeferred):asyncio.run(handler.project_sources(jobs.get(identifier)))
    assert jobs.get(identifier)['state']=='waiting_retry' and jobs.get(identifier)['next_run_at']
    assert not conn.in_transaction
    asyncio.run(handler.project_sources(jobs.get(identifier)))
    assert jobs.get(identifier)['state']=='succeeded'
    assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM artifact_write_intent').fetchone()[0]==0
    SubscriptionRepo(conn).add({'id':'sub','title':'沧元图','kind':'tv','tmdb_id':229192,'enabled':True})
    with conn:
        conn.execute('UPDATE resource_origin SET last_seen_at=?',(iso(utcnow()+timedelta(seconds=1)),))
    newer=handler.enqueue_source_due(utcnow())
    assert len(newer)==1
    jobs.finish(newer[0],'failed','fixture')
    assert handler.enqueue_source_due(utcnow())==[]


def test_withdrawn_index_defers_existing_projection_without_publishing_partial_state(published):
    conn,series,_,_=published
    jobs=JobStore(conn);handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,None))
    identifier=handler.enqueue_source_projection(series)
    with conn:conn.execute('UPDATE episode_series SET active_snapshot_id=NULL WHERE id=?',(series,))
    with pytest.raises(_JobDeferred):asyncio.run(handler.project_sources(jobs.get(identifier)))
    assert jobs.get(identifier)['state']=='waiting_retry'
    assert jobs.get(identifier)['failure_code']=='episode_index_not_ready'
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM episode_source_projection').fetchone()[0]==0


def test_job_reports_missing_and_stale_sources_across_pages(published, monkeypatch):
    from app.services.episode_identity import source_projection as module

    monkeypatch.setattr(module, 'SOURCE_PAGE_SIZE', 1)
    conn, series, _, _ = published
    bind(conn, '沧元图', 'https://115.com/s/no-number')
    expired = bind(conn, '沧元图 S01E01', 'https://115.com/s/stale')
    with conn:
        conn.execute('UPDATE resource_origin SET stale_at=? WHERE id=?', (iso(utcnow()-timedelta(days=1)), expired))
    jobs = JobStore(conn)
    handler = EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn, jobs, lambda _: None, None))
    identifier = handler.enqueue_source_projection(series)
    with pytest.raises(_JobDeferred):
        asyncio.run(handler.project_sources(jobs.get(identifier)))
    asyncio.run(handler.project_sources(jobs.get(identifier)))
    assert jobs.get(identifier)['stage'] == 'source_issues'
    assert jobs.events(identifier)[-1]['detail'] == '已核对 2 条来源，跳过 2 条（缺少集号 1 条，来源不可用 1 条）'
    assert not conn.execute('SELECT 1 FROM episode_source_statement_head WHERE active=1').fetchone()
    assert not conn.execute('SELECT 1 FROM transfer_job').fetchone()

"""Metadata work owns file connections and never starts transfers or other workers."""
import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest

from app.db import Database
from app.job_center.constants import _JobDeferred
from app.job_center.episode_identity_jobs import EpisodeIdentityJobs, EpisodeIdentityJobDependencies
from app.job_center.store import JobStore
from test_episode_metadata_collection import provider


def prepared(tmp_path):
    conn=sqlite3.connect(tmp_path/'metadata-jobs.sqlite');conn.row_factory=sqlite3.Row
    Database.run_migrations(conn)
    jobs=JobStore(conn)
    item=jobs.enqueue(module='resources',kind='episode_metadata_sync',title='同步',source='manual',
                      target_type='episode_tmdb',target_id='229192')['job']
    return conn,jobs,item


def test_metadata_job_saves_with_own_connection_without_transaction_over_network(tmp_path):
    conn,jobs,job=prepared(tmp_path)
    source=provider()
    original=source.media_details
    async def read(*args,**kwargs):
        assert not conn.in_transaction
        return await original(*args,**kwargs)
    source.media_details=AsyncMock(side_effect=read)
    handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,source))
    asyncio.run(handler.execute(job))
    result=jobs.get(job['id'])
    assert result['state']=='succeeded'
    assert json.loads(result['metadata_json'])['complete']
    assert conn.execute('SELECT count(*) FROM episode_provider_snapshot').fetchone()[0]==1
    assert conn.execute('SELECT count(*) FROM episode_series').fetchone()[0]==1
    assert conn.execute('SELECT count(*) FROM episode_index_snapshot').fetchone()[0]==1
    assert conn.execute('SELECT count(*) FROM episode_index_variant').fetchone()[0]>0
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_identity_runtime'").fetchone()
    assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0]==0
    assert not conn.in_transaction
    conn.close()


def test_incomplete_metadata_keeps_facts_and_persistent_retry(tmp_path):
    conn,jobs,job=prepared(tmp_path)
    source=provider();source.episode_groups.side_effect=RuntimeError('credential-must-not-leak')
    handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,source))
    with pytest.raises(_JobDeferred):
        asyncio.run(handler.execute(job))
    result=jobs.get(job['id'])
    assert result['state']=='waiting_retry' and result['next_run_at']
    assert result['failure_code']=='episode_metadata_incomplete'
    assert conn.execute('SELECT complete FROM episode_provider_snapshot').fetchone()[0]==0
    conn.close()


def test_cancellation_drains_and_rolls_back_the_file_owner(tmp_path, monkeypatch):
    import threading
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    conn,jobs,job=prepared(tmp_path)
    entered,release,closed=threading.Event(),threading.Event(),threading.Event()
    from app import file_work
    class Tracked(sqlite3.Connection):
        def close(self):
            super().close();closed.set()
    def connect(path):
        own=sqlite3.connect(path,factory=Tracked);own.row_factory=sqlite3.Row
        own.execute("PRAGMA foreign_keys=ON");own.execute("PRAGMA busy_timeout=5000")
        return own
    monkeypatch.setattr(file_work,"catalog_connection",connect)
    original=EpisodeMetadataStore.save
    owners=[]
    def paused(store,*args,**kwargs):
        assert store.conn is not conn
        owners.append(store.conn)
        result=original(store,*args,**kwargs)
        entered.set(); release.wait(timeout=5)
        return result
    monkeypatch.setattr(EpisodeMetadataStore,'save',paused)
    handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,provider()))
    async def scenario():
        task=asyncio.create_task(handler.execute(job))
        for _ in range(100):
            if entered.is_set(): break
            await asyncio.sleep(.01)
        assert entered.is_set()
        task.cancel();await asyncio.sleep(.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError): await task
    asyncio.run(scenario())
    assert conn.execute('SELECT count(*) FROM episode_provider_snapshot').fetchone()[0]==0
    assert len(owners)==1
    assert closed.is_set()
    conn.close()


def test_failed_provider_does_not_persist_exception_text(tmp_path):
    conn,jobs,job=prepared(tmp_path)
    source=provider();source.media_details.side_effect=RuntimeError('https://private.invalid/?api_key=secret')
    handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,source))
    with pytest.raises(_JobDeferred):asyncio.run(handler.execute(job))
    result=jobs.get(job['id'])
    assert result['state']=='waiting_retry' and result['failure_detail'] is None
    assert 'secret' not in json.dumps(result)
    conn.close()


def test_due_metadata_is_bounded_deduplicated_and_does_not_starve_later_works(tmp_path):
    conn,jobs,_job=prepared(tmp_path)
    conn.executemany("INSERT INTO subscription(id,title,tmdb_id,kind,enabled,created_at) VALUES(?,'剧集',?,'tv',1,'2026-01-01')",
                     ((f'sub-{i}',i) for i in range(1,31)))
    conn.execute("INSERT INTO subscription(id,title,tmdb_id,kind,enabled,created_at) VALUES('paused','暂停',999,'tv',0,'2026-01-01')")
    conn.commit()
    source=provider()
    handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,source))
    assert len(handler.enqueue_due())==25
    assert len(handler.enqueue_due())==5
    assert handler.enqueue_due()==[]
    assert not source.media_details.called
    assert conn.execute("SELECT count(*) FROM job_run WHERE target_id='999'").fetchone()[0]==0
    conn.close()


def test_repeated_season_count_mismatch_rechecks_at_normal_cadence_then_recovers(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from app.pipeline_store import utcnow
    import app.job_center.episode_identity_jobs as module

    # Use a fixed clock for delays, but do not change clocks for observed facts.
    now = utcnow()
    monkeypatch.setattr(module, 'utcnow', lambda: now)
    conn, jobs, job = prepared(tmp_path)
    source = provider()
    season = source.media_details.return_value['seasons'][0]
    season['episodeCount'] = 211
    eps = [{'id': i + 400, 'season': 1, 'episode': i} for i in range(1, 214)]
    source.season_details.side_effect = lambda _, n: {
        'season': n, 'episodes': eps if n == 1 else [], 'rawEpisodeCount': len(eps) if n == 1 else 0,
    }
    source.episode_groups.return_value = []
    handler = EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn, jobs, lambda _: None, source))

    def expect_wait(attempt, expected_delay):
        current = jobs.get(job['id'])
        with pytest.raises(_JobDeferred):
            asyncio.run(handler.execute({**current, 'attempt_count': attempt}))
        result = jobs.get(job['id'])
        assert result['state'] == 'waiting_retry'
        assert result['failure_code'] == 'episode_metadata_count_mismatch'
        assert datetime.fromisoformat(result['next_run_at']) == now + expected_delay
        assert json.loads(result['metadata_json'])['complete'] is False
        return result

    first = expect_wait(20, timedelta(minutes=1))
    assert '总表为 211 集，分季明细为 213 集' in first['failure_detail']
    # Reordering identical rows does not re-enable short retries.
    eps.reverse()
    expect_wait(21, timedelta(hours=6))
    # A different count or identity is new evidence, not the old disagreement.
    season['episodeCount'] = 212
    expect_wait(22, timedelta(minutes=1))
    eps[0] = {**eps[0], 'id': 9001}
    expect_wait(23, timedelta(minutes=2))
    expect_wait(24, timedelta(hours=6))
    assert [r[0] for r in conn.execute('SELECT complete FROM episode_provider_snapshot')] == [0] * 5
    season['episodeCount'] = len(eps)
    asyncio.run(handler.execute(jobs.get(job['id'])))
    recovered = jobs.get(job['id'])
    assert recovered['state'] == 'succeeded'
    assert recovered['failure_code'] is None and recovered['next_run_at'] is None
    assert json.loads(recovered['metadata_json'])['complete'] is True
    assert 'countDriftSignature' not in json.loads(recovered['metadata_json'])
    assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize('damage', ['ids', 'coordinate', 'filtered', 'groups', 'manifest', 'unknown_count'])
def test_other_incomplete_evidence_never_treated_as_stable_count_drift(tmp_path, damage):
    conn, jobs, job = prepared(tmp_path)
    source = provider()
    source.media_details.return_value['seasons'][0]['episodeCount'] = 1
    raw = source.season_details.side_effect
    def rows(tmdb, season):
        data = raw(tmdb, season)
        if season == 1:
            if damage == 'ids':
                data['episodes'][1]['id'] = data['episodes'][0]['id']
            elif damage == 'coordinate':
                data['episodes'][1]['episode'] = data['episodes'][0]['episode']
            elif damage == 'filtered':
                data['rawEpisodeCount'] = 3
        return data
    source.season_details.side_effect = rows
    if damage == 'groups':
        source.episode_groups.side_effect = RuntimeError('private endpoint')
    elif damage == 'manifest':
        source.media_details.return_value['seasonRowsComplete'] = False
    elif damage == 'unknown_count':
        source.media_details.return_value['seasons'][0]['episodeCountKnown'] = False
    handler = EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn, jobs, lambda _: None, source))
    with pytest.raises(_JobDeferred):
        asyncio.run(handler.execute(job))
    current = jobs.get(job['id'])
    assert current['failure_code'] == 'episode_metadata_incomplete'
    assert not json.loads(current['metadata_json'])['complete']
    assert 'countDriftSignature' not in json.loads(current['metadata_json'])
    conn.close()


def test_count_drift_is_not_consecutive_across_transport_failure(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from app.pipeline_store import utcnow
    import app.job_center.episode_identity_jobs as module

    now = utcnow()
    monkeypatch.setattr(module, 'utcnow', lambda: now)
    conn, jobs, job = prepared(tmp_path)
    source = provider()
    source.media_details.return_value['seasons'][0]['episodeCount'] = 1
    handler = EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn, jobs, lambda _: None, source))
    def run_attempt(attempt):
        with pytest.raises(_JobDeferred):
            asyncio.run(handler.execute({**jobs.get(job['id']), 'attempt_count': attempt}))
        return jobs.get(job['id'])
    first = run_attempt(1)
    assert first['failure_code'] == 'episode_metadata_count_mismatch'
    source.media_details.side_effect = ConnectionError('private URL')
    interrupted = run_attempt(2)
    assert interrupted['failure_code'] == 'episode_metadata_sync_failed'
    assert not interrupted['failure_detail']
    source.media_details.side_effect = None
    again = run_attempt(3)
    assert again['failure_code'] == 'episode_metadata_count_mismatch'
    assert datetime.fromisoformat(again['next_run_at']) == now + timedelta(minutes=1)
    assert datetime.fromisoformat(run_attempt(4)['next_run_at']) == now + timedelta(hours=6)
    conn.close()

def test_oscillating_counts_back_off_without_calling_them_stable():
    from datetime import timedelta
    from app.job_center.episode_identity_jobs import _count_drift_retry

    job = {'attempt_count': 200, 'failure_code': 'episode_metadata_incomplete'}
    for n, minutes in enumerate([1, 2, 4, 8, 15, 15, 15]):
        count, delay = _count_drift_retry(job, str(n % 2))
        assert delay == timedelta(minutes=minutes)
        job.update(failure_code='episode_metadata_count_mismatch', metadata_json=json.dumps({
            'countDriftSignature': str(n % 2), 'countDriftShortChecks': count,
        }))
    assert _count_drift_retry(job, '0') == (0, timedelta(hours=6))

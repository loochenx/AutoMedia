"""Upgrade and public-boundary checks for the current-only media pipeline."""
import json
import sqlite3

import pytest

from app.db import Database
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.migrations import discover
from app.migrations.v104_retire_presentation_observation import VERSION as PRESENTATION_RETIREMENT
from app.migrations.v86_retire_remote_inventory import RETIRED_TABLES, VERSION, apply
from app.config import AppConfig, AppPaths
from app.application.pipeline_delivery_context import DeliveryContextError
from test_pipeline_engine import engine_for, movie_subscription


def v85_database(monkeypatch):
    import app.db as db
    original = db.run_post_v15_migrations
    modules = discover()
    def earlier(conn, applied):
        for number, version, module in modules:
            if number < 86 and version not in applied:
                module.apply(conn)
    monkeypatch.setattr(db, 'run_post_v15_migrations', earlier)
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    Database.run_migrations(conn)
    monkeypatch.setattr(db, 'run_post_v15_migrations', original)
    conn.execute("INSERT INTO subscription(id,tmdb_id,kind,title,created_at) VALUES('sub',901,'movie','历史电影','2026-01-01')")
    conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,next_run_at,created_at,updated_at)
        VALUES('old','sub',901,'movie','历史电影',0,0,'completed',NULL,'2026-01-01','2026-01-01')""")
    conn.commit()
    return conn


def test_upgrade_removes_execution_tables_and_preserves_historical_business_facts(monkeypatch):
    conn = v85_database(monkeypatch)
    before = dict(conn.execute("SELECT * FROM pipeline_task WHERE id='old'").fetchone())
    with conn:
        apply(conn)
    assert dict(conn.execute("SELECT * FROM pipeline_task WHERE id='old'").fetchone()) == before
    assert conn.execute('SELECT COUNT(*) FROM subscription').fetchone()[0] == 1
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not tables.intersection(RETIRED_TABLES)
    assert not conn.execute("SELECT 1 FROM automation_schedule WHERE id='emby.sync'").fetchone()
    Database.run_migrations(conn)
    before.update(episode_hold_reason=None, episode_held_at=None, notice_attempted_at=None, replaces_task_id=None)
    assert conn.execute('SELECT COUNT(*) FROM schema_migration WHERE version=?',(VERSION,)).fetchone()[0] == 1
    assert dict(conn.execute("SELECT * FROM pipeline_task WHERE id='old'").fetchone()) == before
    assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_upgrade_rejects_unfinished_historical_work_without_deleting_inventory(monkeypatch):
    conn = v85_database(monkeypatch)
    conn.execute("UPDATE pipeline_task SET state='transferring' WHERE id='old'")
    conn.commit()
    with pytest.raises(RuntimeError, match='未完成的历史任务'), conn:
        apply(conn)
    assert conn.execute("SELECT state FROM pipeline_task WHERE id='old'").fetchone()[0] == 'transferring'
    assert all(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() for table in RETIRED_TABLES)
    assert not conn.execute('SELECT 1 FROM schema_migration WHERE version=?',(VERSION,)).fetchone()


def test_retired_settings_are_removed_from_disk_without_losing_current_configuration(tmp_path, monkeypatch):
    path = tmp_path/'config.json'
    monkeypatch.setattr(AppPaths,'CONFIG',path)
    retired = {'embyEnabled':True,'embyBaseURL':'http://old.invalid','drivembyPilot':{'enabled':True},
               'drivembyObservation':{'enabled':True},'scrapeMode':'emby'}
    path.write_text(json.dumps({**AppConfig(tempDir='/incoming',targetDir='/Media').to_dict(), **retired}))
    config = AppConfig.load()
    saved = json.loads(path.read_text())
    assert config.tempDir == '/incoming' and config.targetDir == '/Media'
    assert not retired.keys() & saved.keys()
    assert config.inventory == {'source':'filesystem'}


def test_upgrade_cancels_outstanding_presentation_jobs_and_keeps_history():
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        Database.run_migrations(conn)
        store = JobStore(conn)
        states = ('queued', 'running', 'waiting_user', 'waiting_resource', 'waiting_retry')
        active = {
            state: store.enqueue(module='sync', kind='presentation_observe', title='旧版展示识别',
                                 source='test', target_id=state)['job']['id']
            for state in states
        }
        failed = store.enqueue(module='sync', kind='presentation_observe', title='旧版失败记录',
                               source='test')['job']['id']
        unrelated = store.enqueue(module='system', kind='strm_video_sizes', title='在途大小维护',
                                  source='test')['job']
        stamp = '2026-12-01T00:00:00Z'
        for state, job_id in active.items():
            conn.execute(
                """UPDATE job_run SET state=?, next_run_at=?, lease_until=?, progress_current=1,
                   progress_total=4, failure_code='http_429' WHERE id=?""",
                (state, stamp, stamp, job_id),
            )
        conn.execute("UPDATE job_run SET state='failed', failure_code='http_429' WHERE id=?", (failed,))
        failed_before = store.get(failed)
        conn.execute('DELETE FROM schema_migration WHERE version=?', (PRESENTATION_RETIREMENT,))
        conn.commit()

        Database.run_migrations(conn)
        Database.run_migrations(conn)

        for state, job_id in active.items():
            job = store.get(job_id)
            assert job['state'] == 'cancelled' and job['completed_at']
            assert job['next_run_at'] is job['lease_until'] is job['failure_code'] is None
            assert (job['progress_current'], job['progress_total']) == (1, 4)
            assert conn.execute('SELECT COUNT(*) FROM job_event WHERE job_id=?', (job_id,)).fetchone()[0] == 2
            event = conn.execute(
                "SELECT from_state, to_state, detail FROM job_event WHERE job_id=? AND to_state='cancelled'", (job_id,),
            ).fetchone()
            assert tuple(event) == (state, 'cancelled', '展示识别功能已停用')
        assert store.get(failed) == failed_before
        assert JobReadModel(conn, store).detail(f'job:{failed}')['canRetry'] is False
        assert store.get(unrelated['id']) == unrelated
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.close()


def test_unconfigured_install_never_creates_an_unfrozen_or_legacy_task(tmp_path):
    conn, engine = engine_for(tmp_path, configured=False)
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    with pytest.raises(DeliveryContextError,match='inventory_delivery_scope_not_ready'):
        engine.store.create_task(subscription)
    assert conn.execute('SELECT COUNT(*) FROM pipeline_task').fetchone()[0] == 0


def test_removed_endpoints_are_api_errors_and_old_switches_cannot_be_reenabled(monkeypatch):
    from test_api_auth import authenticated_client
    client, csrf = authenticated_client(monkeypatch)
    try:
        observation = '/api/v1/assets/presentation-observations/old'
        for route in ['/api/v1/servers','/api/v1/library-mappings','/api/v1/settings/drivemby/tasks',
                      '/api/v1/library/poster/server/item', observation]:
            response = client.get(route)
            assert response.status_code == 404
            assert response.headers['content-type'].startswith('application/json')
        assert client.post(observation + '/retry', headers={'X-CSRF-Token':csrf}).status_code == 404
        for values in [{'embyEnabled':True},{'drivembyPilot':{'enabled':True}},
                       {'drivembyObservation':{'enabled':True}}, {'drivembyUsername':'old'},
                       {'drivembyConnectionPassword':'old'}, {'clearDrivembyConnection':True}]:
            assert client.patch('/api/v1/settings',json=values,headers={'X-CSRF-Token':csrf}).status_code == 422
        settings=client.get('/api/v1/settings').json()
        assert not {'embyEnabled','embyBaseURL','drivembyPilot','drivembyObservation',
                    'drivembyConnectionConfigured','scrapeMode'}.intersection(settings)
        assert not any(item['id']=='emby.sync' for item in client.get('/api/v1/operations').json()['items'])
    finally:
        client.__exit__(None,None,None)

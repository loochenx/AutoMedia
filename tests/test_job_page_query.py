"""The page read owns a snapshot/connection and keeps the public contract."""

import asyncio
import json
import sqlite3
import threading

import pytest

from app.contracts.api_responses import JobPage
from app.db import Database
from app.job_center.page_query import JobPageFilters, job_page_json
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore


@pytest.fixture
def conn(tmp_path):
    value = sqlite3.connect(tmp_path / 'pages.sqlite')
    value.row_factory = sqlite3.Row
    Database.run_migrations(value)
    yield value
    value.close()


@pytest.fixture
def owner_closed(monkeypatch):
    from app import file_work
    closed = threading.Event()

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            super().close()
            closed.set()

    def connect(path):
        owned = sqlite3.connect(path, factory=TrackedConnection)
        owned.row_factory = sqlite3.Row
        owned.execute('PRAGMA foreign_keys=ON')
        owned.execute('PRAGMA busy_timeout=5000')
        return owned

    monkeypatch.setattr(file_work, 'catalog_connection', connect)
    return closed


def test_page_uses_own_readonly_connection_and_preserves_encoded_contract(conn, monkeypatch, owner_closed):
    store = JobStore(conn)
    job = store.enqueue(module='system', kind='runtime_maintenance', title='运行维护', source='scheduled')['job']
    store.finish(job['id'], 'succeeded', '完成')
    expected = JobPage.model_validate(JobReadModel(conn, store).list(limit=200)).model_dump(
        mode='json', by_alias=True, exclude_unset=True,
    )
    original = JobReadModel.list
    caller = threading.get_ident()
    seen = []

    def read(reader, **options):
        assert reader.conn is reader.store.conn and reader.conn is reader.tasks.conn
        assert reader.conn is not conn and threading.get_ident() != caller
        assert reader.conn.in_transaction
        assert reader.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            reader.conn.execute("UPDATE job_run SET title='changed'")
        seen.append(reader.conn)
        return original(reader, **options)

    monkeypatch.setattr(JobReadModel, 'list', read)
    assert json.loads(asyncio.run(job_page_json(conn, JobPageFilters(limit=200)))) == expected
    assert len(seen) == 1
    assert owner_closed.is_set()
    assert store.get(job['id'])['title'] == '运行维护'


def test_cancel_interrupts_sql_and_drains_the_read_owner(conn, monkeypatch, owner_closed):
    started = threading.Event()
    seen = []

    def slow(reader, **_options):
        seen.append(reader.conn)
        started.set()
        reader.conn.execute('''WITH RECURSIVE many(n) AS (
            VALUES(1) UNION ALL SELECT n+1 FROM many WHERE n<100000000)
            SELECT SUM(n) FROM many''').fetchone()
        pytest.fail('cancellation must interrupt the query')

    monkeypatch.setattr(JobReadModel, 'list', slow)

    async def scenario():
        task = asyncio.create_task(job_page_json(conn, JobPageFilters()))
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(.01)
        assert started.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    assert owner_closed.is_set()


def test_list_projection_matches_full_rows_for_every_task_state(conn):
    from app.domain import TaskState
    conn.execute("INSERT INTO subscription(id,title,tmdb_id,kind,enabled,created_at) VALUES('projection','剧集',229192,'tv',1,'2026-01-01')")
    for index, state in enumerate(TaskState):
        for variant, policy in enumerate(('asset_delivery_v1', 'legacy_emby', 'unknown_policy')):
            task = {
                'id': f'projection-{index}-{variant}', 'subscription_id': 'projection',
                'tmdb_id': 229192, 'title': '剧集', 'media_kind': 'tv', 'season': 1, 'episode': index * 3 + variant + 1,
                'state': state.value, 'created_at': '2026-01-01', 'updated_at': '2026-01-02',
                'completed_at': '2026-01-02' if state.value in {'adopted','completed'} else None,
                'completion_policy': policy, 'business_stage': 'asset_delivery',
                'delivery_hold_reason': 'delivery_key_changed' if variant == 1 else None,
                'episode_hold_reason': 'scheduled' if variant == 2 else None,
                'failure_stage': 'transfer', 'failure_code': 'season_unknown', 'failure_detail': '等待确认',
                'retryable': 1, 'next_run_at': '2026-01-03',
                # These potentially large fields must not be needed to render a card.
                'delivery_context_json': json.dumps({'unused': 'x' * 65536}),
            }
            conn.execute(f"INSERT INTO pipeline_task({','.join(task)}) VALUES({','.join('?' for _ in task)})", tuple(task.values()))
    conn.commit()
    reader = JobReadModel(conn, JobStore(conn))
    expected = {f"media:{row['id']}": reader.media.item(dict(row)) for row in conn.execute('SELECT * FROM pipeline_task')}
    page = reader.list(module='media', limit=200)
    assert {item['id']: item for item in page['items']} == expected


def test_attention_reason_filters_before_cursor_and_preserves_task_history(conn):
    conn.execute("INSERT INTO subscription(id,title,tmdb_id,kind,enabled,created_at) VALUES('series','剧集',229192,'tv',1,'2026-01-01')")
    samples = (
        ('withdrawn', 1, 'transferring', 'original_file_interpretation_withdrawn', None),
        ('late', 2, 'transferring', 'identity_original_transfer_review', 'file_not_matched'),
        ('timeout', 3, 'failed', None, 'transfer_timeout'),
        ('file', 4, 'failed', None, 'file_identity_unconfirmed'),
        ('other', 5, 'awaiting_selection', None, None),
        ('archived', 6, 'cancelled', 'identity_original_transfer_review', None),
    )
    conn.executemany("""INSERT INTO pipeline_task
        (id,episode,state,delivery_hold_reason,failure_code,subscription_id,tmdb_id,title,media_kind,
         season,created_at,updated_at,completion_policy)
        VALUES (?,?,?,?,?,'series',229192,'剧集','tv',1,'2026-01-01','2026-01-02','asset_delivery_v1')""", samples)
    conn.commit()
    before = tuple(conn.iterdump())
    result = asyncio.run(job_page_json(conn, JobPageFilters(attention='original_transfer', limit=1)))
    page = json.loads(result)
    assert [item['id'] for item in page['items']] == ['media:late']
    assert page['items'][0]['pipelineState'] == 'transferring'
    next_page = json.loads(asyncio.run(job_page_json(
        conn, JobPageFilters(attention='original_transfer', limit=1, cursor=page['nextCursor']),
    )))
    assert [item['id'] for item in next_page['items']] == ['media:timeout']
    assert next_page['nextCursor'] is None
    model = JobReadModel(conn, JobStore(conn))
    assert [item['id'] for item in model.list(attention='episode_mapping')['items']] == ['media:withdrawn']
    assert [item['id'] for item in model.list(attention='original_file')['items']] == ['media:file']
    assert model.list(function='system', attention='original_transfer')['items'] == []
    assert tuple(conn.iterdump()) == before


def test_numbering_wait_agrees_across_job_filters_counts_details_and_audit(conn):
    from tools.task_recovery_audit import audit

    conn.executemany("""INSERT INTO subscription(id,title,tmdb_id,kind,enabled,created_at)
        VALUES(?,'剧集',?,'tv',?,'2026-01-01')""", [('active', 1, 1), ('paused', 2, 0)])
    conn.executemany("""INSERT INTO pipeline_task
        (id,episode,state,subscription_id,tmdb_id,episode_hold_reason,next_run_at,title,media_kind,
         season,created_at,updated_at,completion_policy)
        VALUES (?,?,?,?,?,?,?,'剧集','tv',1,'2026-01-01','2026-01-02','asset_delivery_v1')""", [
        ('numbering', 1, 'waiting_resource', 'active', 1, None, None),
        ('legacy-event', 2, 'waiting_resource', 'active', 1, None, None),
        ('empty', 3, 'waiting_resource', 'active', 1, None, None),
        ('link-backoff', 4, 'pending_search', 'active', 1, None, '2099-01-01T00:00:00+00:00'),
        ('scheduled', 5, 'waiting_resource', 'active', 1, 'scheduled', None),
        ('paused-task', 1, 'waiting_resource', 'paused', 2, None, None),
    ])
    conn.executemany("""INSERT INTO pipeline_event
        (id,task_id,stage,to_state,level,detail,created_at)
        VALUES (?,?,?,?,'info',?,?)""", [
        ('current', 'numbering', 'resource_numbering', 'waiting_resource', '来源编号', '2026-01-02'),
        ('old-format', 'legacy-event', 'search', 'waiting_resource', '尚无该集经过核对的资源。详情', '2026-01-02'),
        ('superseded', 'empty', 'resource_numbering', 'waiting_resource', '来源编号', '2026-01-01'),
        ('newer', 'empty', 'search', 'waiting_resource', '暂无资源', '2026-01-02'),
        ('retry', 'link-backoff', 'link_check', 'pending_search', '链接失效', '2026-01-02'),
        ('held', 'scheduled', 'resource_numbering', 'waiting_resource', '来源编号', '2026-01-02'),
        ('inactive', 'paused-task', 'resource_numbering', 'waiting_resource', '来源编号', '2026-01-02'),
    ])
    conn.commit()
    before = tuple(conn.iterdump())
    model = JobReadModel(conn, JobStore(conn))
    attention = model.list(states=['waiting_user', 'failed'])
    assert [item['id'] for item in attention['items']] == ['media:legacy-event', 'media:numbering']
    for item in attention['items']:
        assert item['state'] == model.detail(item['id'])['state'] == 'waiting_user'
        assert item['pipelineState'] == 'waiting_resource'
        assert item['resourceWait'] == {'reason': 'source_numbering'}
    waiting = model.list(states=['waiting_resource', 'waiting_retry'])
    assert [item['id'] for item in waiting['items']] == [
        'media:link-backoff', 'media:empty', 'media:paused-task', 'media:scheduled',
    ]
    summary = model.summary()
    assert summary['attentionCount'] == summary['functions']['search']['waitingUser'] == 2
    assert summary['functions']['search']['waitingResource'] == 3
    assert summary['functions']['search']['waitingRetry'] == 1

    first = json.loads(asyncio.run(job_page_json(
        conn, JobPageFilters(states=('waiting_user', 'failed'), attention='episode_mapping', limit=1),
    )))
    second = json.loads(asyncio.run(job_page_json(conn, JobPageFilters(
        states=('waiting_user', 'failed'), attention='episode_mapping', limit=1, cursor=first['nextCursor'],
    ))))
    assert [item['id'] for item in first['items'] + second['items']] == ['media:legacy-event', 'media:numbering']
    assert second['nextCursor'] is None
    report = audit(conn)
    assert [(item['id'], item['action']) for item in report['items']] == [
        ('legacy-event', 'choose_source_or_mapping'), ('numbering', 'choose_source_or_mapping'),
    ]
    waits = {item['id']: item for item in report['waiting']}
    assert waits['empty']['resourceWait'] == {'reason': 'no_verified_resource'}
    assert waits['link-backoff']['resourceWait'] == {'reason': 'link_backoff', 'retryAt': '2099-01-01T00:00:00+00:00'}
    assert 'resourceWait' not in waits['scheduled']
    assert waits['paused-task']['action'] == 'wait_for_resource'
    assert tuple(conn.iterdump()) == before

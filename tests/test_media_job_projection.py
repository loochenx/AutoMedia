"""Batching preserves real receipt attribution and bounds query/parameter work."""

import sqlite3

import pytest

from app.job_center.media_projection import MediaJobProjection
from app.pipeline_store import PipelineStore


@pytest.fixture
def projection():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE asset_delivery_receipt(id TEXT PRIMARY KEY,task_id TEXT UNIQUE,committed_at TEXT)')
    conn.execute('''CREATE TABLE presentation_observation(
        id TEXT PRIMARY KEY,source_receipt_id TEXT,state TEXT,updated_at TEXT,
        checked_at TEXT,result_json TEXT,last_error TEXT)''')
    conn.execute('CREATE INDEX presentation_observation_by_receipt ON presentation_observation(source_receipt_id)')
    yield MediaJobProjection(conn, PipelineStore(conn))
    conn.close()


def media(number):
    return {'id':str(number), 'title':'测试剧', 'media_kind':'tv', 'state':'completed',
            'season':1, 'episode':number, 'created_at':'2026-10-29T01:00:00Z',
            'updated_at':'2026-10-29T02:00:00Z', 'completion_policy':'asset_delivery_v1',
            'delivery_receipt_id':'receipt-'+str(number)}


@pytest.mark.parametrize('count,queries', [(1,1),(200,1),(901,3)])
def test_one_page_uses_bounded_bulk_reads_and_same_public_projection(projection, count, queries):
    tasks = [media(i) for i in range(count)]
    conn = projection.conn
    with conn:
        conn.executemany('INSERT INTO asset_delivery_receipt VALUES(?,?,?)',
                         [(t['delivery_receipt_id'],t['id'],'2026-10-29T02:00:00Z') for t in tasks])
        conn.execute('INSERT INTO presentation_observation VALUES(?,?,?,?,?,?,?)',
                     ('observation','receipt-0','indexed','2026-10-29T03:00:00Z','2026-10-29T03:00:00Z','{}',None))
    expected = [projection.item(task) for task in tasks]
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        actual = projection.items(tasks)
    finally:
        conn.set_trace_callback(None)
    assert actual == expected
    assert actual[0]['assetDeliveredAt'] == '2026-10-29T02:00:00Z'
    assert actual[0]['presentationStatus'] == 'indexed'
    assert len(statements) == queries


def test_missing_and_other_tasks_receipts_do_not_manufacture_delivery_facts(projection):
    task = media(0)
    conn = projection.conn
    with conn:
        conn.execute('INSERT INTO asset_delivery_receipt VALUES(?,?,?)', ('receipt-0','another-task','2026-10-29T02:00:00Z'))
    before = conn.total_changes
    item = projection.items([task])[0]
    assert item['assetDeliveredAt'] is None and item['presentationObservedAt'] is None
    assert item == projection.item(task)
    assert conn.total_changes == before
    plan = conn.execute('EXPLAIN QUERY PLAN SELECT * FROM presentation_observation WHERE source_receipt_id=?', ('receipt-0',))
    assert any('presentation_observation_by_receipt' in row['detail'] for row in plan)


def test_list_and_summary_read_event_stage_only_for_cancelled_tasks(tmp_path):
    from app.db import Database
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore

    conn = sqlite3.connect(tmp_path / 'events.sqlite')
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    stamp = '2026-10-29T00:00:00+00:00'
    with conn:
        conn.execute("INSERT INTO subscription(id,title,tmdb_id,kind,created_at) VALUES ('sub','电影',901,'movie',?)", (stamp,))
        conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,state,created_at,updated_at)
            VALUES ('done','sub',901,'movie','电影','completed',?,?)""", (stamp,stamp))
        conn.execute("""INSERT INTO pipeline_event(id,task_id,stage,created_at)
            VALUES ('event-done','done','search',?)""", (stamp,))
        conn.execute('ALTER TABLE pipeline_event RENAME TO stored_event')
        conn.execute('''CREATE VIEW pipeline_event AS SELECT id,task_id,subscription_id,
            probe_stage(stage) AS stage,from_state,to_state,level,detail,created_at FROM stored_event''')
    calls = []
    conn.create_function('probe_stage',1,lambda value:calls.append(value) or value)
    model = JobReadModel(conn, JobStore(conn))
    assert model.list(module='media')['items'][0]['state'] == 'succeeded'
    model.summary()
    assert calls == [], 'Completed tasks do not need historical event stages.'
    with conn:
        conn.execute("""INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,state,created_at,updated_at)
            VALUES ('cancelled','sub',901,'movie','电影','cancelled',?,?)""", (stamp,stamp))
        conn.execute("""INSERT INTO stored_event(id,task_id,stage,created_at)
            VALUES ('event-cancelled','cancelled','organize',?)""", (stamp,))
    items = model.list(module='media')['items']
    assert next(row for row in items if row['id']=='media:cancelled')['function']=='organize'
    model.summary()
    assert calls and set(calls)=={'organize'}
    conn.close()

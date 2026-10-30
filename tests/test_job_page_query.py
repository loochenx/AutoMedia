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

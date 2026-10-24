"""Summary aggregation preserves visibility while avoiding repeated job scans."""
from datetime import datetime, timedelta, timezone
import sqlite3
import uuid
from types import SimpleNamespace

from app.db import Database
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore


def test_summary_one_job_aggregation_keeps_hidden_active_queue_and_clearable_rules(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / 'summary.sqlite')
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    jobs = JobStore(conn)
    now = datetime(2026, 10, 21, tzinfo=timezone.utc)
    monkeypatch.setattr('app.job_center.read_model.utcnow', lambda: now)

    def add(module, state, *, hidden=False, due=None):
        identifier = jobs.enqueue(module=module, kind='summary_fixture', title='fixture', source='test', target_id=uuid.uuid4().hex)['job']['id']
        with conn:
            conn.execute('UPDATE job_run SET state=?,history_hidden_at=?,next_run_at=?,created_at=? WHERE id=?',
                         (state, now.isoformat() if hidden else None, due, now.isoformat(), identifier))
        return identifier

    add('resources', 'queued', due=(now + timedelta(hours=1)).isoformat())
    add('resources', 'waiting_retry', hidden=True, due=(now - timedelta(minutes=45)).isoformat())
    add('sync', 'running')
    add('system', 'failed')
    add('system', 'cancelled')
    add('system', 'succeeded', hidden=True)
    add('system', 'failed', hidden=True)
    unsupported = add('system', 'failed')
    with conn:
        conn.execute("UPDATE job_run SET module='retired_extension' WHERE id=?", (unsupported,))
    model = JobReadModel(conn, SimpleNamespace(), jobs)
    traced = []
    conn.set_trace_callback(traced.append)
    try:
        summary = model.summary()
    finally:
        conn.set_trace_callback(None)
    assert summary['modules']['resources']['queued'] == 1
    assert summary['modules']['resources']['waitingRetry'] == 0
    assert summary['modules']['sync']['running'] == 1
    assert summary['modules']['system']['failed'] == 1
    assert summary['modules']['system']['cancelled'] == 1
    assert summary['modules']['system']['succeeded'] == 0
    assert summary['queue']['search'] == {'queued': 2, 'running': 0, 'oldestWaitSeconds': 2700}
    assert summary['queue']['sync']['running'] == 1
    assert summary['clearableCount'] == 1
    assert summary['clearableFailedCount'] == 2
    assert summary['attentionCount'] == 1
    assert summary['queue'] == model.queue_summary()
    reads = [query for query in traced if query.lstrip().upper().startswith(('SELECT', 'WITH'))]
    assert len(reads) == 3
    assert sum('FROM job_run' in query for query in reads) == 1
    conn.close()

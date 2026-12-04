"""Summary aggregation preserves visibility while avoiding repeated job scans."""
from datetime import datetime, timedelta, timezone
import sqlite3
import uuid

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
    model = JobReadModel(conn, jobs)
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


def test_series_status_batch_is_bounded_and_preserves_unknown_values(tmp_path):
    from app.episode_store import EpisodeCache
    from app.db import Database
    import sqlite3
    conn = sqlite3.connect(tmp_path / 'status.sqlite')
    conn.row_factory = sqlite3.Row
    try:
        Database.run_migrations(conn)
        conn.executemany("INSERT INTO tmdb_series_status VALUES(?,?,'2026-01-01')", ((i, 'Ended' if i % 2 else '') for i in range(1, 806)))
        conn.commit()
        traced = []
        conn.set_trace_callback(traced.append)
        result = EpisodeCache(conn).series_statuses([*range(1, 807), 1])
        assert len(result) == 805 and 806 not in result
        assert result[1] == 'Ended' and result[2] is None
        assert len([sql for sql in traced if sql.startswith('SELECT')]) == 3
    finally:
        conn.close()


def test_retired_relay_failures_are_not_actionable_but_keep_history(tmp_path):
    import pytest
    from app.job_center.commands import JobCommands

    with sqlite3.connect(tmp_path / "relay-history.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        Database.run_migrations(conn)
        store = JobStore(conn)
        read = JobReadModel(conn, store)
        commands = JobCommands(conn, read.tasks, store, read)

        def fail(kind, code):
            row = store.enqueue(module="system", kind=kind, title="fixture", source="test",
                                target_id=uuid.uuid4().hex)["job"]
            conn.execute("UPDATE job_run SET state='failed',failure_code=? WHERE id=?", (code, row["id"]))
            return "job:" + row["id"]

        retired = fail("strm_video_size_maintain", "size_relay_migration_required")
        current = fail("strm_video_size_maintain", "binding_root_unavailable")
        unrelated = fail("runtime_maintenance", "size_relay_migration_required")
        uncoded = fail("strm_video_size_maintain", None)

        summary = read.summary()
        assert summary["modules"]["system"]["failed"] == 3
        assert summary["attentionCount"] == summary["clearableFailedCount"] == 3
        expected = {current, unrelated, uncoded}
        assert {item["id"] for item in read.list(states=["failed"])["items"]} == expected
        notifications = read.notifications()
        assert notifications["unread"] == 3
        assert {item["id"] for item in notifications["items"]} == expected
        assert read.track([retired, current])["missingIds"] == [retired]
        detail = read.detail(retired)
        assert detail["error"]["code"] == "size_relay_migration_required"
        assert detail["canRetry"] is False
        with pytest.raises(ValueError, match="大小中继已移除"):
            commands.retry(retired)
        assert commands.clear_failed()["deletedJobs"] == 3
        assert read.detail(retired)["state"] == "failed"


def test_sync_alert_resolves_only_after_same_channel_and_mode_succeeds(tmp_path):
    with sqlite3.connect(tmp_path / "telegram-alert.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        Database.run_migrations(conn)
        store = JobStore(conn)
        read = JobReadModel(conn, store)
        conn.execute("UPDATE notification_read_state SET read_before=NULL, cleared_before=NULL WHERE id=1")

        def sync(channel, mode, state, stamp):
            row = store.enqueue(module="sync", kind="telegram_sync", title="fixture", source="test",
                                target_type="telegram_channel", target_id=channel, mode=mode)["job"]
            conn.execute("UPDATE job_run SET state=?,updated_at=?,completed_at=?,failure_code=? WHERE id=?",
                         (state, stamp, stamp, "telegram_unreachable" if state == "failed" else None, row["id"]))
            return "job:" + row["id"]

        recovered = sync("channel-a", "incremental", "failed", "2026-12-01T01:00:00Z")
        still_failed = sync("channel-b", "incremental", "failed", "2026-12-01T01:00:00Z")
        proof = sync("channel-a", "incremental", "succeeded", "2026-12-01T02:00:00Z")
        sync("channel-b", "recent", "succeeded", "2026-12-01T02:00:00Z")
        sync("channel-b", "incremental", "succeeded", "2026-12-01T00:30:00Z")
        sync("channel-b", "incremental", "running", "2026-12-01T03:00:00Z")

        assert read.summary()["modules"]["sync"]["failed"] == 1
        assert [item["id"] for item in read.notifications()["items"]] == [still_failed]
        assert read.notifications()["unread"] == 1
        assert read.track([recovered, still_failed])["missingIds"] == [recovered]
        assert not read.detail(recovered)["canRetry"]
        assert read.detail(still_failed)["canRetry"]
        store.clear_completed()
        assert read.detail(proof)["state"] == "succeeded"
        assert read.notifications()["unread"] == 1

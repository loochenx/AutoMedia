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
    assert sum('GROUP BY module, state' in query for query in reads) == 1
    assert summary['humanFunctions']['system'] == 0
    assert summary['historyFunctions']['system'] == 2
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


def test_retirement_migration_archives_relay_jobs_and_preserves_history(tmp_path, monkeypatch):
    import pytest
    from app import migrations
    from app.job_center.commands import JobCommands
    from tools.nas_release import database_facts, migration_preserves_facts

    live, before = tmp_path / "retirement.sqlite", tmp_path / "before.sqlite"
    with sqlite3.connect(live) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        legacy = [entry for entry in migrations.discover() if entry[0] < 118]
        with monkeypatch.context() as patch:
            patch.setattr(migrations, "discover", lambda: legacy)
            Database.run_migrations(conn)
        store = JobStore(conn)

        def add(kind, state, code):
            row = store.enqueue(module="system", kind=kind, title="fixture", source="test",
                                target_id=uuid.uuid4().hex)["job"]
            conn.execute("UPDATE job_run SET state=?,failure_code=? WHERE id=?", (state, code, row["id"]))
            return row["id"]

        failed = add("strm_video_size_maintain", "failed", "size_relay_migration_required")
        completed = add("strm_video_size_maintain", "succeeded", None)
        running = add("strm_video_size_maintain", "running", None)
        unrelated = add("runtime_maintenance", "failed", "size_relay_migration_required")
        terminal_facts = {key: store.get(key) for key in (failed, completed)}
        events = store.events(running)
        conn.commit()
        with sqlite3.connect(before) as snapshot:
            conn.backup(snapshot)

        Database.run_migrations(conn)
        trial = tuple(conn.iterdump())
        Database.run_migrations(conn)
        assert tuple(conn.iterdump()) == trial
        columns, facts = database_facts(before)
        assert migration_preserves_facts(before, live, columns, facts)
        for key, original in terminal_facts.items():
            archived = store.get(key)
            assert archived.pop("retired_at")
            assert archived == original

        assert store.get(running)["state"] == "cancelled"
        retirement_event = store.events(running)[-1]
        assert store.events(running)[:-1] == events
        assert (retirement_event["from_state"], retirement_event["to_state"]) == ("running", "cancelled")

        read = JobReadModel(conn, store)
        commands = JobCommands(conn, read.tasks, store, read)
        assert read.summary()["attentionCount"] == 1
        assert {item["id"] for item in read.notifications()["items"]} == {"job:" + unrelated}
        archived_id = "job:" + failed
        assert read.track([archived_id])["missingIds"] == [archived_id]
        assert read.detail(archived_id)["error"]["code"] == "size_relay_migration_required"
        assert read.detail(archived_id)["canRetry"] is False
        with pytest.raises(ValueError, match="已退役"):
            commands.retry(archived_id)
        with pytest.raises(ValueError, match="已退役"):
            store.retry(failed)

        # An unrelated data rewrite cannot be hidden behind a retirement marker.
        conn.execute("UPDATE job_run SET title='changed' WHERE id=?", (unrelated,))
        conn.commit()
        assert not migration_preserves_facts(before, live, columns, facts)
        assert commands.clear_failed()["deletedJobs"] == 1
        assert read.detail(archived_id)["state"] == "failed"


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


def test_summary_skips_recovery_search_for_successful_sync_history(tmp_path):
    """Bound SQLite work independently of CPU speed and cache warmth."""
    with sqlite3.connect(tmp_path / "history.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        Database.run_migrations(conn)
        store = JobStore(conn)
        for channel in range(250):
            job = store.enqueue(module="sync", kind="telegram_sync", title="fixture", source="test",
                                target_type="telegram_channel", target_id=str(channel))["job"]
            conn.execute("UPDATE job_run SET state='succeeded' WHERE id=?", (job["id"],))
        ticks = 0

        def progress():
            nonlocal ticks
            ticks += 1
            return 0

        conn.set_progress_handler(progress, 1000)
        try:
            summary = JobReadModel(conn, store).summary()
        finally:
            conn.set_progress_handler(None, 0)
        assert summary["modules"]["sync"]["succeeded"] == 250
        assert ticks < 250


def test_global_reconcile_history_requires_latest_same_scope_success(tmp_path):
    with sqlite3.connect(tmp_path / "reconcile-history.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        Database.run_migrations(conn)
        store = JobStore(conn)
        read = JobReadModel(conn, store)
        def run(scope, state, hour):
            job = store.enqueue(module="system", kind="subscription_reconcile", mode="reconcile",
                                source="schedule", title="fixture", target_type="subscription", target_id=scope)["job"]
            stamp = f"2026-12-24T{hour:02}:00:00+00:00"
            conn.execute("UPDATE job_run SET state=?,created_at=?,updated_at=?,completed_at=? WHERE id=?",
                         (state,stamp,stamp,stamp,job["id"]))
            return job["id"]
        failed = run("all","failed",10)
        later = "2026-12-25T10:00:00+00:00"
        conn.execute("UPDATE automation_schedule SET enabled=1, next_run_at=? WHERE id='subscription.reconcile'", (later,))
        assert read.detail(failed)["nextOperationAt"] == later
        conn.execute("UPDATE automation_schedule SET enabled=0 WHERE id='subscription.reconcile'")
        assert "nextOperationAt" not in read.detail(failed)
        run("one","succeeded",11)
        assert "laterSuccess" not in read.detail(failed)
        success = run("all","succeeded",12)
        view = read.detail(failed)
        assert view["state"] == "failed" and view["canRetry"] is False
        assert view["laterSuccess"]["jobId"] == "job:" + success
        run("all","failed",13)
        assert "laterSuccess" not in read.detail(failed)

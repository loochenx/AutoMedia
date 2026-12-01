"""Durable presentation job tests with SQLite and fake read adapters only."""

from __future__ import annotations

from app.job_center.commands import JobCommands

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.job_center.constants import _JobDeferred
from app.job_center.capabilities import JobExecution
from app.job_center.presentation_jobs import PresentationJobs
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.migrations import v103_presentation_rate_limit
from app.pipeline_store import iso, parse_iso, utcnow
from test_presentation_observation import (
    FakeClient,
    config,
    credentials,
    make_database,
)


class Center:
    def __init__(self, conn):
        self.conn = conn
        self.store = JobStore(conn)

    def _checkpoint(self, _job_id: str) -> None:
        return None


class Harness:
    def __init__(self, tmp_path: Path, result=None):
        root = tmp_path / "media"
        root.mkdir()
        self.conn = make_database(tmp_path / "jobs.sqlite", root)
        with self.conn:
            v103_presentation_rate_limit.apply(self.conn)
        self.center = Center(self.conn)
        self.config = config(root)
        self.credentials = credentials()
        self.calls = 0
        self.result = result or SimpleNamespace(
            status="confirmed", reason="file_evidence_matches", retry_after=None
        )

        harness = self

        class Adapter:
            def __init__(self, _client, _binding):
                pass

            async def confirm(self, _expected):
                harness.calls += 1
                return harness.result

        self.jobs = PresentationJobs(
            JobExecution(self.conn, self.center.store, self.center._checkpoint, lambda x: x, lambda: self.config),
            config_getter=lambda: self.config,
            credentials_getter=lambda: dict(self.credentials),
            adapter_factory=Adapter,
            client_factory=FakeClient,
        )

    def acquire(self):
        job = self.center.store.acquire_for_lane("sync")
        assert job is not None
        return job


@pytest.fixture
def harness(tmp_path):
    value = Harness(tmp_path)
    yield value
    value.conn.close()


def metadata(row) -> dict:
    return json.loads(row["metadata_json"])


def test_enqueue_freezes_context_and_nonsecret_settings_then_deduplicates(harness):
    first = harness.jobs.enqueue("observation", "test")
    second_count = harness.jobs.enqueue_due()
    job = harness.center.store.get(first["job"]["id"])
    frozen = metadata(job)
    assert first["deduplicated"] is False
    assert second_count == 0
    assert frozen["presentationContext"]["root_id"] == "root"
    assert frozen["presentationContext"]["source_receipt_id"] == "receipt"
    assert frozen["assetVersionId"] == "version"
    assert len(frozen["contextFingerprint"]) == 64
    assert len(frozen["settingsFingerprint"]) == 64
    assert "secret" not in job["metadata_json"]


def test_scheduled_enqueue_is_database_only_and_freezes_settings_before_execution(harness):
    def no_runtime_read():
        raise AssertionError("scheduler accessed runtime settings")

    harness.jobs.config_getter = no_runtime_read
    harness.jobs.credentials_getter = no_runtime_read
    assert harness.jobs.enqueue_due() == 1
    job = harness.center.store.get(
        harness.jobs.observations.state("observation")["job_id"]
    )
    assert metadata(job)["settingsFingerprint"] is None


def test_terminal_job_id_can_be_replaced_without_losing_history(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.finish(first["id"], "succeeded", "simulated old terminal job")
    second = harness.jobs.enqueue("observation", "scheduled")["job"]
    observation = harness.jobs.observations.state("observation")
    assert second["id"] != first["id"]
    assert observation["job_id"] == second["id"]
    assert harness.center.store.get(first["id"])["state"] == "succeeded"


def test_successful_observation_is_independent_of_asset_delivery(harness):
    queued = harness.jobs.enqueue("observation", "test")["job"]
    running = harness.acquire()
    assert running["id"] == queued["id"]
    asyncio.run(harness.jobs.execute(running))
    observation = harness.jobs.observations.state("observation")
    task = harness.conn.execute(
        "SELECT state,asset_delivery_status FROM pipeline_task WHERE id='task'"
    ).fetchone()
    assert harness.calls == 1
    assert (observation["state"], observation["last_error"]) == ("indexed", None)
    assert tuple(task) == ("completed", "delivered")
    assert harness.center.store.get(running["id"])["progress_current"] == 1


def test_settings_change_after_enqueue_never_calls_adapter_or_indexes(harness):
    harness.jobs.enqueue("observation", "test")
    running = harness.acquire()
    harness.credentials["drivemby.access_token"] = "rotated"
    asyncio.run(harness.jobs.execute(running))
    observation = harness.jobs.observations.state("observation")
    assert harness.calls == 0
    assert (observation["state"], observation["last_error"]) == (
        "binding_changed",
        "presentation_settings_changed",
    )


def test_context_change_after_enqueue_is_durably_recorded_without_adapter(harness):
    harness.jobs.enqueue("observation", "test")
    running = harness.acquire()
    with harness.conn:
        harness.conn.execute("UPDATE asset_root SET binding_version=2 WHERE id='root'")
    asyncio.run(harness.jobs.execute(running))
    observation = harness.jobs.observations.state("observation")
    assert harness.calls == 0
    assert (observation["state"], observation["last_error"]) == (
        "binding_changed",
        "presentation_context_changed",
    )


def test_stale_observation_is_durably_blocked_without_starving_next(harness):
    with harness.conn:
        harness.conn.execute("INSERT INTO asset_version SELECT 'broken-version',asset_id,'broken',observation_json,scan_id,created_at FROM asset_version WHERE id='version'")
        harness.conn.execute("INSERT INTO presentation_observation SELECT 'broken',root_id,'broken-version',source_receipt_id,state,job_id,created_at,updated_at,metadata_json,result_json,last_error,checked_at FROM presentation_observation WHERE id='observation'")
    assert harness.jobs.enqueue_due() == 1
    assert harness.jobs.observations.state('broken')['state'] == 'binding_changed'
    assert harness.jobs.observations.state('broken')['last_error'] == 'presentation_context_changed'
    assert harness.jobs.observations.state('observation')['job_id']
    assert harness.calls == 0


def test_full_observation_uses_its_own_binding_with_legacy_pilot_disabled(harness):
    mapping = {k:v for k,v in harness.config['drivembyObservation'].items() if k not in {'kind','tmdbId'}}
    harness.config['drivembyObservation'] = {'enabled':False}
    harness.config['drivembyObservation'] = mapping
    harness.jobs.enqueue('observation', 'test')
    asyncio.run(harness.jobs.execute(harness.acquire()))
    assert harness.calls == 1
    assert harness.jobs.observations.state('observation')['state'] == 'indexed'


def test_context_change_during_adapter_cannot_commit_indexed(tmp_path):
    value = Harness(tmp_path)

    class MutatingAdapter:
        def __init__(self, _client, _binding):
            pass

        async def confirm(self, _expected):
            value.calls += 1
            with value.conn:
                value.conn.execute("UPDATE asset_root SET binding_version=2 WHERE id='root'")
            return SimpleNamespace(
                status="confirmed", reason="file_evidence_matches", retry_after=None
            )

    value.jobs.adapter_factory = MutatingAdapter
    value.jobs.enqueue("observation", "test")
    asyncio.run(value.jobs.execute(value.acquire()))
    observation = value.jobs.observations.state("observation")
    assert observation["state"] == "binding_changed"
    assert observation["last_error"] == "presentation_context_changed"
    value.conn.close()


def test_pending_evidence_keeps_same_job_in_waiting_retry(tmp_path):
    value = Harness(
        tmp_path,
        SimpleNamespace(status="pending", reason="catalog_size_pending", retry_after=90),
    )
    queued = value.jobs.enqueue("observation", "test")["job"]
    with pytest.raises(_JobDeferred):
        asyncio.run(value.jobs.execute(value.acquire()))
    job = value.center.store.get(queued["id"])
    observation = value.jobs.observations.state("observation")
    assert (job["state"], job["failure_code"]) == (
        "waiting_retry",
        "catalog_size_pending",
    )
    assert observation["state"] == "pending"
    assert observation["job_id"] == queued["id"]
    assert value.jobs.enqueue_due() == 0
    value.conn.close()


def test_429_cooldown_survives_worker_restart_and_defers_a_new_job(harness):
    h = harness
    h.result = SimpleNamespace(status="pending", reason="http_429", retry_after=7200)
    first = h.jobs.enqueue("observation", "scheduled")["job"]
    with pytest.raises(_JobDeferred):
        asyncio.run(h.jobs.execute(h.acquire()))
    actual = h.center.store.get(first["id"])
    assert actual["state"] == "waiting_retry" and actual["failure_code"] == "http_429"
    assert parse_iso(actual["next_run_at"]) > utcnow() + timedelta(seconds=7195)
    assert h.calls == 1

    h.center.store.finish(first["id"], "cancelled", "test cancellation")
    restarted = PresentationJobs(
        h.jobs.execution,
        config_getter=h.jobs.config_getter,
        credentials_getter=h.jobs.credentials_getter,
        adapter_factory=h.jobs.adapter_factory,
        client_factory=h.jobs.client_factory,
    )
    second = restarted.enqueue("observation", "scheduled")["job"]
    with pytest.raises(_JobDeferred):
        asyncio.run(restarted.execute(h.acquire()))
    waiting = h.center.store.get(second["id"])
    assert (waiting["failure_code"], waiting["next_run_at"]) == (
        "drivemby_rate_limit_cooldown", actual["next_run_at"],
    )
    assert h.calls == 1
    assert restarted.observations.state("observation")["last_error"] == "http_429"

    with h.conn:
        expired = iso(utcnow() - timedelta(seconds=1))
        h.conn.execute("UPDATE presentation_rate_limit SET retry_at=?", (expired,))
        h.conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (expired, second["id"]))
    h.result = SimpleNamespace(status="pending", reason="http_429", retry_after=30)
    with pytest.raises(_JobDeferred):
        asyncio.run(restarted.execute(h.acquire()))
    waiting = h.center.store.get(second["id"])
    assert parse_iso(waiting["next_run_at"]) > utcnow() + timedelta(seconds=115)
    assert h.calls == 2

    with h.conn:
        h.conn.execute("UPDATE presentation_rate_limit SET retry_at=?", (expired,))
        h.conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (expired, second["id"]))
    h.result = SimpleNamespace(status="confirmed", reason="file_evidence_matches", retry_after=None)
    asyncio.run(restarted.execute(h.acquire()))
    assert h.calls == 3
    assert restarted.observations.state("observation")["state"] == "indexed"
    assert h.conn.execute("SELECT COUNT(*) FROM presentation_rate_limit").fetchone()[0] == 0


def test_pausing_observation_can_settle_jobs_during_cooldown(harness):
    h = harness
    h.result = SimpleNamespace(status="pending", reason="http_429", retry_after=90)
    first = h.jobs.enqueue("observation", "scheduled")["job"]
    with pytest.raises(_JobDeferred):
        asyncio.run(h.jobs.execute(h.acquire()))
    cooldown = h.center.store.get(first["id"])["next_run_at"]
    h.config["drivembyObservation"]["enabled"] = False
    h.jobs.configuration_changed()

    asyncio.run(h.jobs.execute(h.acquire()))
    assert h.calls == 1
    assert h.jobs.observations.state("observation")["state"] == "not_configured"
    assert h.conn.execute("SELECT retry_at FROM presentation_rate_limit").fetchone()[0] == cooldown


def test_user_cancel_stays_cancelled_until_explicit_observation_retry(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.request_cancel(first["id"])
    assert harness.center.store.get(first["id"])["state"] == "cancelled"
    assert harness.jobs.enqueue_due() == 0
    second = harness.jobs.retry("observation")["job"]
    assert second["id"] != first["id"]
    assert harness.jobs.observations.state("observation")["job_id"] == second["id"]


def test_public_job_retry_dispatches_through_observation_state_machine(harness):
    with harness.conn:
        harness.conn.execute(
            """CREATE TABLE job_relation(
                 job_id TEXT NOT NULL,item_type TEXT NOT NULL,item_id TEXT NOT NULL,
                 relation_type TEXT NOT NULL,title TEXT,created_at TEXT NOT NULL,
                 PRIMARY KEY(job_id,item_type,item_id,relation_type))"""
        )
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.request_cancel(first["id"])
    read_model = JobReadModel(harness.conn, harness.center.store)
    result = JobCommands(read_model.conn, read_model.tasks, read_model.store, read_model, retry_presentation=harness.jobs.retry).retry(f"job:{first['id']}")
    replacement = harness.jobs.observations.state("observation")["job_id"]
    assert result["id"] == f"job:{replacement}"
    assert result["kind"] == "presentation_observe"
    assert result["state"] == "queued"
    assert result["events"][0]["toState"] == "queued"
    assert replacement != first["id"]


def test_public_presentation_retry_fails_closed_without_job_center(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.request_cancel(first["id"])
    read_model = JobReadModel(harness.conn, harness.center.store)
    with pytest.raises(ValueError, match="展示观察重试服务不可用"):
        JobCommands(read_model.conn, read_model.tasks, read_model.store, read_model).retry(f"job:{first['id']}")
    assert harness.center.store.get(first["id"])["state"] == "cancelled"
    assert harness.jobs.observations.state("observation")["job_id"] == first["id"]


def test_public_presentation_retry_rejects_mismatched_observation_identity(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.request_cancel(first["id"])
    with harness.conn:
        harness.conn.execute(
            "UPDATE job_run SET metadata_json='{}' WHERE id=?", (first["id"],)
        )
    read_model = JobReadModel(harness.conn, harness.center.store)
    with pytest.raises(ValueError, match="展示观察任务缺少可重试目标"):
        JobCommands(read_model.conn, read_model.tasks, read_model.store, read_model, retry_presentation=harness.jobs.retry).retry(f"job:{first['id']}")
    assert harness.jobs.observations.state("observation")["job_id"] == first["id"]


def test_unexpected_failed_job_requires_explicit_observation_retry(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.finish(
        first["id"], "failed", "adapter crashed", failure_code="unexpected"
    )
    assert harness.jobs.enqueue_due() == 0
    second = harness.jobs.retry("observation")["job"]
    assert second["id"] != first["id"]


def test_configuration_change_does_not_revive_an_operator_cancel(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.request_cancel(first["id"])
    harness.credentials["drivemby.access_token"] = "new-token"
    assert harness.jobs.configuration_changed() == 0
    assert harness.jobs.enqueue_due() == 0
    assert harness.jobs.observations.state("observation")["job_id"] == first["id"]


def test_configuration_change_supersedes_waiting_job_and_queues_fresh_identity(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.finish(
        first["id"],
        "waiting_retry",
        "wait",
        next_run_at="2099-01-01T00:00:00+00:00",
    )
    harness.credentials["drivemby.access_token"] = "new-token"
    changed = harness.jobs.configuration_changed()
    observation = harness.jobs.observations.state("observation")
    second = harness.center.store.get(observation["job_id"])
    assert changed == 1
    assert harness.center.store.get(first["id"])["state"] == "cancelled"
    assert second["id"] != first["id"] and second["state"] == "queued"
    assert metadata(second)["settingsFingerprint"] is None
    asyncio.run(harness.jobs.execute(harness.acquire()))
    updated = harness.center.store.get(second["id"])
    assert metadata(updated)["settingsFingerprint"] != metadata(first)["settingsFingerprint"]


def test_configuration_change_requests_running_cancel_then_scheduler_requeues(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    running = harness.acquire()
    assert running["id"] == first["id"]
    harness.credentials["drivemby.access_token"] = "new-token"
    assert harness.jobs.configuration_changed() == 1
    assert harness.center.store.get(first["id"])["cancel_requested"] == 1
    assert harness.jobs.enqueue_due() == 0
    harness.center.store.finish(first["id"], "cancelled", "safe checkpoint")
    assert harness.jobs.enqueue_due() == 1
    replacement = harness.jobs.observations.state("observation")["job_id"]
    assert replacement != first["id"]


def test_blocked_observation_can_retry_after_configuration_change(harness):
    first = harness.jobs.enqueue("observation", "test")["job"]
    harness.center.store.finish(first["id"], "succeeded", "negative result recorded")
    with harness.conn:
        harness.conn.execute(
            """UPDATE presentation_observation
                  SET state='not_configured',last_error='drivemby_not_configured'
                WHERE id='observation'"""
        )
    assert harness.jobs.configuration_changed() == 1
    observation = harness.jobs.observations.state("observation")
    assert observation["state"] == "pending"
    assert observation["job_id"] != first["id"]

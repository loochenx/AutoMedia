"""Regression gates for orchestration boundaries and transaction ownership."""

from __future__ import annotations

import ast
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from datetime import timedelta
from app.pipeline_store import utcnow
from unittest.mock import AsyncMock, Mock

import pytest

from app.db import Database, SubscriptionRepo
from app.domain import TaskState
from app.job_center import JobCenter
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.runtime_scheduler import RuntimeScheduler

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def connection(tmp_path):
    conn = sqlite3.connect(tmp_path / "framework.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(conn)
    yield conn
    conn.close()


def test_domain_components_cannot_import_orchestration_owners():
    modules = [
        APP / "services" / f"pipeline_{name}.py"
        for name in ("subscriptions", "resources", "manual", "intake")
    ]
    for package, expected_module in (("resource_catalog", "queries.py"), ("pipeline_store", "lifecycle.py")):
        directory = APP / package
        implementations = list(directory.rglob("*.py"))
        assert directory / expected_module in implementations
        modules.extend(implementations)
    for path in modules:
        tree = ast.parse(path.read_text())
        forbidden = {"app.runtime", "app.services.pipeline", "app.job_center.center"}
        imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert not imports & forbidden, path.name


def test_job_dependency_dtos_have_no_untyped_or_owner_capabilities():
    for path in (APP / "job_center").glob("*_jobs.py"):
        tree = ast.parse(path.read_text())
        assert not any(
            isinstance(n, ast.Import) and any(a.name == "weakref" for a in n.names)
            for n in ast.walk(tree)
        ), path.name
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name.endswith("Dependencies"):
                for field in node.body:
                    if isinstance(field, ast.AnnAssign):
                        names = {
                            n.id for n in ast.walk(field.annotation) if isinstance(n, ast.Name)
                        }
                        assert not names & {"Any", "JobCenter", "PipelineEngine"}, (
                            path.name,
                            ast.unparse(field),
                        )


def test_repositories_do_not_construct_application_or_inventory_services():
    tree = ast.parse((APP / "repositories.py").read_text())
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert not any(module.startswith(("app.application.", "app.services.")) for module in imports)


def test_composed_repositories_share_the_owner_connection(connection):
    pipeline = PipelineStore(connection)
    catalog = ResourceCatalog(connection)
    for name in ("lifecycle", "events", "candidates", "transfers"):
        assert getattr(pipeline, "_" + name).conn is connection
    for name in ("origins", "coverage", "queries", "validation", "fetch"):
        assert getattr(catalog, "_" + name).conn is connection
    assert catalog._origins.coverage is catalog.coverage
    assert catalog._coverage.coverage is catalog.coverage


def test_composed_transition_does_not_commit_an_outer_delivery_transaction(connection):
    subscriptions = SubscriptionRepo(connection)
    subscription = {
        "id": "atomic",
        "tmdb_id": 999,
        "title": "原子提交",
        "kind": "movie",
        "enabled": True,
    }
    subscriptions.add(subscription)
    tasks = PipelineStore(connection)
    task, _ = tasks.create_task(subscription)
    before = len(tasks.events(task["id"]))
    with pytest.raises(RuntimeError, match="interrupted"):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            tasks.transition(task["id"], TaskState.SEARCHING, "search", "候选已准备", commit=False)
            connection.execute("UPDATE subscription SET title='不应提交' WHERE id='atomic'")
            raise RuntimeError("interrupted")
    assert tasks.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value
    assert len(tasks.events(task["id"])) == before
    assert (
        connection.execute("SELECT title FROM subscription WHERE id='atomic'").fetchone()[0]
        == "原子提交"
    )


def test_catalog_conversion_dictionaries_are_shared_but_database_owners_are_not(connection):
    first, second = ResourceCatalog(connection), ResourceCatalog(connection)
    assert first._s2t is second._s2t
    assert first._t2s is second._t2s
    assert first._title_forms("機動戰士") == second._title_forms("機動戰士")


def test_scheduler_only_enqueues_external_maintenance(connection, monkeypatch):
    jobs = Mock()
    scheduler = RuntimeScheduler(connection, jobs)
    # Any accidental provider or local-media access on a scheduling tick fails.
    monkeypatch.setattr(
        "app.services.pansou.PansouSearchEngine.health", AsyncMock(side_effect=AssertionError)
    )
    monkeypatch.setattr(
        "app.services.local_mutations.recover_local_mutations", Mock(side_effect=AssertionError)
    )
    scheduler.tick()
    jobs.enqueue_runtime_maintenance.assert_called_once_with()
    for name in (
        "asset_catalog",
        "video_size_maintenance",
        "delivery_size_intents",
    ):
        getattr(jobs, name).enqueue_due.assert_called_once()


def test_runtime_scheduler_start_is_idempotent_and_stop_waits(connection):
    scheduler = RuntimeScheduler(connection, Mock())

    async def run():
        scheduler.start()
        first = scheduler.task
        scheduler.start()
        assert scheduler.task is first
        assert first and first.get_name() == "runtime-scheduler"
        await scheduler.stop()
        assert first.done() and scheduler.task is None

    asyncio.run(run())


def test_runtime_maintenance_runs_in_system_worker_and_deduplicates(connection):
    pipeline = SimpleNamespace(
        config=SimpleNamespace(),
        _refresh_pansou_health_if_due=AsyncMock(),
        _prune_caches_if_due=Mock(),
        _prune_task_events_if_due=Mock(),
        _flush_ingest_notices=AsyncMock(),
    )
    jobs = JobCenter(connection, pipeline, SimpleNamespace())
    first, duplicate = jobs.enqueue_runtime_maintenance(), jobs.enqueue_runtime_maintenance()
    assert duplicate["jobId"] == first["jobId"]
    job = jobs.store.acquire_for_lane("system")
    assert job["kind"] == "runtime_maintenance"
    asyncio.run(jobs._execute(job))
    pipeline._refresh_pansou_health_if_due.assert_awaited_once()
    pipeline._prune_caches_if_due.assert_called_once()
    pipeline._flush_ingest_notices.assert_awaited_once()


def test_idle_ticks_do_not_create_an_internal_job_every_thirty_seconds(connection):
    jobs = Mock()
    scheduler = RuntimeScheduler(connection, jobs)
    now = utcnow()
    scheduler.tick(now)
    for seconds in (30, 60, 120, 240):
        scheduler.tick(now + timedelta(seconds=seconds))
    jobs.enqueue_runtime_maintenance.assert_called_once()
    scheduler.tick(now + timedelta(seconds=300))
    assert jobs.enqueue_runtime_maintenance.call_count == 2


def test_enqueue_event_failure_rolls_back_own_savepoint_and_keeps_outer_transaction(connection, monkeypatch):
    from app.job_center.store import JobStore

    subscriptions = SubscriptionRepo(connection)
    subscriptions.add({"id": "enqueue-owner", "tmdb_id": 8123, "title": "before",
                       "kind": "movie", "enabled": True})
    jobs = JobStore(connection)

    def failed_event(*_args, **_kwargs):
        raise sqlite3.IntegrityError("event_write_fixture_failure")

    monkeypatch.setattr(jobs, "_event_locked", failed_event)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE subscription SET title='outer survives' WHERE id='enqueue-owner'")
        with pytest.raises(sqlite3.IntegrityError, match="event_write_fixture_failure"):
            jobs.enqueue(module="system", kind="owner_fixture", title="failure",
                         source="test", target_id="savepoint-failure")
        assert connection.in_transaction
        assert not connection.execute("SELECT 1 FROM job_run WHERE kind='owner_fixture'").fetchone()
        assert not connection.execute("SELECT 1 FROM job_event").fetchone()
    assert subscriptions.fetch_all(True)[0]["title"] == "outer survives"

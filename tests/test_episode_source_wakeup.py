"""Newly verified source evidence reaches the original waiting task."""
import asyncio
from datetime import timedelta

import pytest

from app.job_center.episode_identity_jobs import EpisodeIdentityJobDependencies, EpisodeIdentityJobs
from app.job_center.store import JobStore
from app.pipeline_store import iso, utcnow
from app.pipeline_store.resource_waits import resource_waits
from app.repositories import write_transaction
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from app.services.episode_identity.source_projection import project_source_page
from app.services.episode_identity.source_store import EpisodeSourceStore
from current_pipeline import engine_for, movie_subscription
from test_episode_provider_publication import observation


@pytest.fixture
def show(tmp_path):
    conn, engine = engine_for(tmp_path)
    sub = {
        **movie_subscription("source-wakeup"), "title": "沧元图", "original_title": None,
        "kind": "tv", "tmdb_id": 229192, "category": "动漫", "season": 1,
    }
    engine.subscription_repo.add(sub)
    yield conn, engine, sub
    conn.close()


def waiting(engine, sub, number):
    task, _ = engine.store.create_task(sub, 1, number)
    asyncio.run(engine.search.run(task))
    return engine.store.get_task(task["id"])


def handler(conn):
    return EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn, JobStore(conn), lambda _: None, None))


def test_projection_recovers_a_late_binding_and_retracts_lost_ownership(show):
    conn, engine, sub = show
    task = waiting(engine, sub, 7)
    resource, _ = engine.resources.ingest("telegram", "沧元图 S01E07", "https://115.com/s/late-bind")
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    with write_transaction(conn):
        assert project_source_page(conn, series, checkpoint=lambda: None).processed == 0
    engine.resources.classify_subscription_work(sub)
    jobs = handler(conn)
    job_id, = jobs.enqueue_source_due(utcnow())
    asyncio.run(jobs.project_sources(jobs.dependencies.jobs.get(job_id)))
    assert engine.store.get_task(task["id"])["state"] == "pending_search"
    with conn:
        conn.execute("DELETE FROM resource_media_binding WHERE resource_id=?", (resource,))
    job_id, = jobs.enqueue_source_due(utcnow())
    asyncio.run(jobs.project_sources(jobs.dependencies.jobs.get(job_id)))
    assert not conn.execute("SELECT 1 FROM episode_source_statement_head WHERE active=1").fetchone()
    assert jobs.enqueue_source_due(utcnow()) == []


def test_old_watermark_repairs_missed_bindings_only_once(show):
    conn, engine, sub = show
    task = waiting(engine, sub, 7)
    engine.resources.ingest("telegram", "沧元图 S01E07", "https://115.com/s/old-bind")
    item, _ = engine.resources.ingest("telegram", "沧元图", "https://115.com/s/no-declaration")
    engine.resources.classify_subscription_work(sub)
    engine.resources.bind_work_identity(item, sub)
    with conn:
        conn.execute("UPDATE episode_source_projection SET completed_at=?", (iso(),))
    jobs = handler(conn)
    job_id, = jobs.enqueue_source_due(utcnow())
    asyncio.run(jobs.project_sources(jobs.dependencies.jobs.get(job_id)))
    assert engine.store.get_task(task["id"])["state"] == "pending_search"
    assert jobs.enqueue_source_due(utcnow()) == []


def test_last_page_wakes_only_the_matching_episode(show):
    conn, engine, sub = show
    origins = {}
    for n in range(1, 102):
        _, origin = engine.resources.ingest("telegram", f"沧元图 S01E{n:02}", f"https://115.com/s/batch-{n}")
        origins[origin] = n
    untouched, _ = engine.store.create_task(sub, 1, 102)
    engine.store.set_fields(untouched["id"], state="waiting_resource")
    task = waiting(engine, sub, origins[max(origins)])
    assert task["state"] == "waiting_resource"
    jobs = handler(conn)
    job_id, = jobs.enqueue_source_due(utcnow())
    asyncio.run(jobs.project_sources(jobs.dependencies.jobs.get(job_id)))
    assert engine.store.get_task(untouched["id"])["state"] == "waiting_resource"
    resumed = engine.store.get_task(task["id"])
    assert resumed["state"] == "pending_search"
    asyncio.run(engine.search.run(resumed))
    assert engine.store.get_task(task["id"])["state"] == "pending_transfer"
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_confirming_an_episode_group_wakes_only_the_confirmed_coordinate_and_rolls_back(show):
    conn, engine, sub = show
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, sub["tmdb_id"])
    target = waiting(engine, sub, 54)
    other = waiting(engine, sub, 66)
    _, origin = engine.resources.ingest("telegram", "沧元图 S02E01", "https://115.com/s/confirm-source")
    engine.resources.classify_subscription_work(sub)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    sources = EpisodeSourceStore(conn)
    with write_transaction(conn):
        statement, = sources.prepare(origin, series)
    for rollback in (True, False):
        conn.execute("BEGIN IMMEDIATE")
        sources.confirm(statement, expected_revision=1, mode="seasonal", variant_id="group:split")
        assert engine.store.get_task(target["id"])["state"] == "pending_search"
        assert engine.store.get_task(other["id"])["state"] == "waiting_resource"
        if rollback:
            conn.rollback()
            assert engine.store.get_task(target["id"])["state"] == "waiting_resource"
        else:
            conn.commit()


def test_only_usable_alternatives_can_end_link_backoff(show):
    conn, engine, sub = show
    dead = "https://115.com/s/disabled"
    engine.resources.ingest("pansou", "沧元图 S01E07", dead)
    expiry = iso(utcnow() + timedelta(hours=1))
    engine.store.cache_link_health([{"url": dead, "state": "bad", "expires_at": expiry}])
    task = waiting(engine, sub, 7)
    assert task["next_run_at"] == expiry
    engine.resources.ingest("telegram", "沧元图 S01E08", "https://115.com/s/other")
    assert engine.classify_collected_resources()["woken"] == 0
    assert engine.store.get_task(task["id"])["next_run_at"] == expiry
    engine.resources.ingest("telegram", "沧元图 S01E07", "https://115.com/s/alternate")
    assert engine.classify_collected_resources()["woken"] == 1
    resumed = engine.store.acquire_next()
    assert resumed and resumed["id"] == task["id"] and not resumed["next_run_at"]
    assert engine.store.active_link_health(dead)["state"] == "bad"


def test_new_unmapped_source_updates_the_numbering_hint_without_dispatch(show):
    conn, engine, sub = show
    task = waiting(engine, sub, 7)
    engine.resources.ingest("telegram", "沧元图 S02E01", "https://115.com/s/needs-numbering")
    assert engine.classify_collected_resources()["woken"] == 0
    current = engine.store.get_task(task["id"])
    assert current["state"] == "waiting_resource"
    from app.pipeline_store.resource_waits import recorded_resource_waits
    assert recorded_resource_waits(conn, [current])[task["id"]]["reason"] == "source_numbering"
    assert resource_waits(conn, [current])[task["id"]]["reason"] == "no_verified_resource"


def test_periodic_eligibility_repairs_waiters_left_by_a_previous_projection(show):
    conn, engine, sub = show
    task = waiting(engine, sub, 7)
    engine.resources.ingest("pansou", "沧元图 S01E07", "https://115.com/s/old-wait")
    assert engine.classify_collected_resources()["woken"] == 1
    engine.store.set_fields(task["id"], state="waiting_resource")
    assert not handler(conn).enqueue_source_due(utcnow())
    assert not engine.resource_refresh_eligibility(sub)["eligible"]
    assert engine.store.get_task(task["id"])["state"] == "pending_search"
    assert not conn.execute("SELECT 1 FROM resource_fetch_job").fetchone()


@pytest.mark.parametrize("fields", [
    {"state": "awaiting_selection"}, {"state": "transferring"}, {"delivery_hold_reason": "review"},
    {"episode_hold_reason": "scheduled"}, {"cloud_file_id": "prior-file"}, {"delivery_intent_id": "prior"},
    {"state": "pending_search", "next_run_at": iso(utcnow() + timedelta(hours=1))},
])
def test_new_source_leaves_protected_and_manual_tasks_alone(show, fields):
    conn, engine, sub = show
    task = waiting(engine, sub, 7)
    before = engine.store.set_fields(task["id"], **fields)
    engine.resources.ingest("pansou", "沧元图 S01E07", "https://115.com/s/protected")
    engine.resources.classify_subscription_work(sub)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    with write_transaction(conn):
        result = project_source_page(conn, series, checkpoint=lambda: None)
    assert result.woken == 0
    assert engine.store.get_task(task["id"]) == before

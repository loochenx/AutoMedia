"""Mapping changes are dispatched through the normal JobCenter and survive restart."""
import asyncio
import json

import pytest

from app.contracts.episode_identity import NativeCoordinate, utc_stamp
from app.job_center import JobCenter
from app.pipeline_store import iso, utcnow
from app.services.episode_identity.associations import EpisodePair, associate_series, withdraw_association
from app.services.episode_identity.inventory_backfill import backfill_inventory_page
from app.services.episode_identity.rematch import due_rematches
from test_episode_associations import add_secondary, command
from test_episode_identity_context import bound as bound
from test_episode_inventory_projection import _file, _scan
from test_episode_task_creation import enable
from test_pipeline_delivery_context import delivery as delivery


def enable_current_scope(conn):
    with conn:
        conn.execute("""UPDATE episode_execution_scope SET state='enabled', enabled_snapshot_id=(
            SELECT active_snapshot_id FROM episode_series WHERE id=series_id)
            WHERE series_id=(SELECT series_id FROM episode_external_series WHERE tmdb_id=777777)""")


@pytest.fixture
def pending(bound, monkeypatch):
    conn, engine, *_ = enable(bound, monkeypatch)
    add_secondary(conn, identifier=777777, provider=77001, count=1, season=1)
    with conn:
        conn.execute("""INSERT INTO episode_execution_scope SELECT s.id,'enabled',1,s.active_snapshot_id,?
            FROM episode_series s WHERE s.primary_tmdb_id=777777""", (utc_stamp(),))
    sub = {"id": "other-order", "title": "另一编号", "kind": "tv", "tmdb_id": 777777, "season": 1}
    engine.subscription_repo.add(sub)
    prior, created = engine.store.create_task(sub, 1, 1)
    assert created
    pair = EpisodePair(NativeCoordinate(777777, 1, 1), NativeCoordinate(229192, 1, 54))
    conn.execute("BEGIN IMMEDIATE")
    association = associate_series(conn, **command(conn, [pair], secondary=777777))
    conn.commit()
    assert association["rematch"] == 1
    assert due_rematches(conn, utcnow()) == []  # The association is preparing.
    enable_current_scope(conn)
    return conn, engine, prior, association["id"]


def ready_inventory(conn, engine):
    library = engine.snapshots.local_reader()
    scan = _scan(conn, library)
    backfill_inventory_page(conn, library.root_id, scan, checkpoint=lambda: None)


def enqueue(conn, engine, task_id):
    center = JobCenter(conn, engine, None)
    center.episode_identity_jobs.enqueue_due()
    center.episode_identity_jobs.enqueue_due()
    row, = conn.execute("SELECT id,target_id FROM job_run WHERE kind='episode_mapping_rematch'")
    assert row["target_id"] == task_id
    assert due_rematches(conn, utcnow()) == []
    return center, row["id"]


@pytest.mark.parametrize("withdraw", [False, True])
def test_scheduler_rematches_the_latest_mapping_after_restart(pending, withdraw):
    conn, engine, prior, association = pending
    ready_inventory(conn, engine)
    _, job_id = enqueue(conn, engine, prior["id"])
    if withdraw:
        conn.execute("BEGIN IMMEDIATE")
        withdraw_association(conn, association, expected_revision=1)
        conn.commit()
        enable_current_scope(conn)

    restarted = JobCenter(conn, engine, None)
    asyncio.run(restarted._worker_step("system"))
    assert restarted.store.get(job_id)["state"] == "succeeded"
    audits = conn.execute("SELECT detail_json FROM episode_identity_event WHERE kind='episode_demand_rematched'").fetchall()
    detail, = [json.loads(row[0]) for row in audits]
    assert detail["previousTaskIds"] == [prior["id"]]
    replacement = engine.store.get_task(detail["taskId"])
    frozen = json.loads(replacement["delivery_context_json"])
    assert frozen["schema"] == 2 and frozen["episode"] == 1
    assert (frozen["output_tmdb_id"], frozen["output_episode"]) == ((777777, 1) if withdraw else (229192, 54))
    assert restarted.store.relations(job_id)[0]["item_id"] == replacement["id"]
    restarted.episode_identity_jobs.enqueue_due()
    assert due_rematches(conn, utcnow()) == []
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (prior["subscription_id"],)).fetchone()[0] == 2
    assert engine.store.get_task(prior["id"])["delivery_context_json"] == prior["delivery_context_json"]
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 0


def test_retry_waits_for_inventory_and_closes_demand_filled_under_another_number(pending):
    conn, engine, prior, _ = pending
    center, job_id = enqueue(conn, engine, prior["id"])
    asyncio.run(center._worker_step("system"))
    job = center.store.get(job_id)
    assert job["state"] == "waiting_retry" and job["next_run_at"] > job["updated_at"]
    assert due_rematches(conn, utcnow()) == []
    _file(engine, 229192, 1, 54)
    ready_inventory(conn, engine)
    with conn:
        conn.execute("UPDATE job_run SET next_run_at=? WHERE id=?", (iso(), job_id))
    restarted = JobCenter(conn, engine, None)
    asyncio.run(restarted._worker_step("system"))
    assert restarted.store.get(job_id)["state"] == "succeeded"
    assert conn.execute("SELECT 1 FROM episode_mapping_rematch").fetchone() is None
    audit = conn.execute("SELECT detail_json FROM episode_identity_event WHERE kind='episode_rematch_already_present'").fetchone()
    assert json.loads(audit[0])["previousTaskId"] == prior["id"]
    assert json.loads(audit[0])["assetVersionId"] == conn.execute("SELECT id FROM asset_version").fetchone()[0]
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (prior["subscription_id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("change", [
    "UPDATE episode_identity_runtime SET execution_enabled=0",
    "UPDATE episode_execution_scope SET state='preparing'",
    "UPDATE subscription SET start_episode=2 WHERE id='other-order'",
    "UPDATE subscription SET archived_at='2026-01-01' WHERE id='other-order'",
])
def test_worker_rechecks_scope_after_enqueue(pending, change):
    conn, engine, prior, _ = pending
    center, job_id = enqueue(conn, engine, prior["id"])
    with conn:
        conn.execute(change)
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    assert due_rematches(conn, utcnow()) == []
    assert conn.execute("SELECT state FROM episode_mapping_rematch").fetchone()[0] == "pending"
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (prior["subscription_id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("case", ["quality", "unprojected_file", "future_air_date"])
def test_unproven_demand_defers_without_creating_or_consuming(pending, case):
    from dataclasses import replace
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations

    conn, engine, prior, _ = pending
    if case == "future_air_date":
        conn.execute("BEGIN IMMEDIATE")
        store = EpisodeMetadataStore(conn)
        revision, provider = store.current(229192)
        season, = provider.seasons
        episode, = season.episodes
        store.save(replace(provider, fetched_at=utc_stamp(), seasons=(
            replace(season, episodes=(replace(episode, air_date="2999-01-01"),)),)), expected_revision=revision)
        publish_observations(conn, 229192)
        conn.commit()
        reason = "identity_rematch_air_date_pending"
    else:
        _file(engine, 229192, 1, 54)
        reason = "identity_rematch_quality_unverified" if case == "quality" else "identity_inventory_unverified"
    ready_inventory(conn, engine)
    with conn:
        if case == "quality":
            conn.execute("UPDATE subscription SET quality='BluRay' WHERE id=?", (prior["subscription_id"],))
        if case == "unprojected_file":
            conn.execute("DELETE FROM episode_inventory_asset")
    center, job_id = enqueue(conn, engine, prior["id"])
    asyncio.run(center._worker_step("system"))
    job = center.store.get(job_id)
    assert (job["state"], job["failure_code"]) == ("waiting_retry", reason)
    assert conn.execute("SELECT state FROM episode_mapping_rematch").fetchone()[0] == "pending"
    assert not conn.execute("SELECT 1 FROM pipeline_task WHERE subscription_id=? AND state!='cancelled'",
                            (prior["subscription_id"],)).fetchone()


def test_interrupted_job_completion_rolls_back_replacement_and_recovers(pending, monkeypatch):
    conn, engine, prior, _ = pending
    ready_inventory(conn, engine)
    center, job_id = enqueue(conn, engine, prior["id"])
    running = center.store.acquire_for_lane("system")
    assert running["id"] == job_id

    def interrupt(*args, **kwargs):
        raise RuntimeError("worker interrupted before completion")

    monkeypatch.setattr(center.store, "finish", interrupt)
    with pytest.raises(RuntimeError, match="worker interrupted"):
        asyncio.run(center._execute(running))
    assert conn.execute("SELECT state FROM episode_mapping_rematch").fetchone()[0] == "pending"
    assert not conn.execute("SELECT 1 FROM episode_identity_event WHERE kind='episode_demand_rematched'").fetchone()
    assert center.store.relations(job_id) == []
    restarted = JobCenter(conn, engine, None)
    assert restarted.store.recover() == 1
    asyncio.run(restarted._worker_step("system"))
    assert restarted.store.get(job_id)["state"] == "succeeded"
    assert len(restarted.store.relations(job_id)) == 1
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (prior["subscription_id"],)).fetchone()[0] == 2


def test_regular_missing_episode_reconciliation_wins_while_job_is_queued(pending):
    conn, engine, prior, _ = pending
    ready_inventory(conn, engine)
    center, job_id = enqueue(conn, engine, prior["id"])
    sub = engine.subscription_repo.get(prior["subscription_id"])
    replacement, created = engine.store.create_task(sub, prior["season"], prior["episode"])
    assert created
    asyncio.run(center._worker_step("system"))
    assert center.store.get(job_id)["state"] == "succeeded"
    assert conn.execute("SELECT state FROM episode_mapping_rematch").fetchone()[0] == "queued"
    detail, = conn.execute("SELECT detail_json FROM episode_identity_event WHERE kind='episode_demand_rematched'")
    assert json.loads(detail[0])["taskId"] == replacement["id"]
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (sub["id"],)).fetchone()[0] == 2


def test_late_transfer_receipt_on_a_linked_transfer_blocks_rematch(pending):
    conn, engine, prior, _ = pending
    ready_inventory(conn, engine)
    center, job_id = enqueue(conn, engine, prior["id"])
    transfer = engine.store.find_or_create_transfer(prior["id"], "https://115.com/s/fake", "drive-a", "/test")
    engine.store.update_transfer(transfer["id"], provider_receive_id="accepted-after-cancellation")
    # Historical rows may only retain the job-to-task link.
    with conn:
        conn.execute("UPDATE pipeline_task SET transfer_job_id=NULL WHERE id=?", (prior["id"],))
    asyncio.run(center._worker_step("system"))
    job = center.store.get(job_id)
    assert (job["state"], job["failure_code"]) == ("waiting_user", "identity_rematch_execution_evidence")
    assert due_rematches(conn, utcnow()) == []
    assert conn.execute("SELECT state FROM episode_mapping_rematch").fetchone()[0] == "pending"
    assert conn.execute("SELECT count(*) FROM pipeline_task WHERE subscription_id=?", (prior["subscription_id"],)).fetchone()[0] == 1

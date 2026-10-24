"""A delivery hold preserves business facts and cannot bypass frozen checks."""

import asyncio

import pytest

from app.application.pipeline_delivery_context import DeliveryContextError
from app.services.pipeline import PipelineEngine
from test_pipeline_delivery_context import delivery as delivery


@pytest.mark.parametrize('state', [
    'pending_search', 'searching', 'pending_transfer', 'transferring',
    'pending_organize', 'organizing', 'pending_strm', 'generating_strm', 'pending_delivery',
])
def test_context_failure_holds_every_stage_without_erasing_facts(delivery, state):
    conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    task = engine.store.set_fields(task['id'], state=state, resume_state='pending_transfer', attempt_count=3)
    engine.config.targetDir = '/changed-after-capture'
    with pytest.raises(DeliveryContextError) as failure:
        asyncio.run(engine.process(task))
    engine._persist_task_failure(task, failure.value)
    current = engine.store.get_task(task['id'])
    assert current['state'] == state
    assert current['resume_state'] == 'pending_transfer'
    assert current['attempt_count'] == 3
    assert current['delivery_hold_reason'] == 'delivery_configuration_changed'
    assert current['delivery_held_at']
    assert engine.store.acquire_next() is None
    assert not engine.store.claim_lease(task['id'], 60)
    engine.store.recover_expired_leases()
    assert engine.store.get_task(task['id'])['state'] == state
    assert conn.execute('SELECT COUNT(*) FROM asset_delivery_receipt').fetchone()[0] == 0


def test_hold_blocks_retry_cancel_and_resume_until_frozen_context_matches(delivery):
    _conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    original = engine.config.targetDir
    engine.config.targetDir = '/changed'
    engine.store.hold_delivery_task(task['id'], 'delivery_configuration_changed')
    for operation in (engine.store.retry, engine.store.cancel):
        with pytest.raises(ValueError, match='交付任务已暂停'):
            operation(task['id'])
    with pytest.raises(DeliveryContextError, match='delivery_configuration_changed'):
        engine.retry_task(task['id'])
    assert engine.store.get_task(task['id'])['delivery_hold_reason']
    engine.config.targetDir = original
    resumed = engine.retry_task(task['id'])
    assert resumed['state'] == 'pending_search'
    assert resumed['delivery_hold_reason'] is None
    assert resumed['attempt_count'] == task['attempt_count']


@pytest.mark.parametrize('state,target', [
    ('searching', 'pending_search'), ('organizing', 'pending_organize'),
    ('generating_strm', 'pending_strm'), ('transferring', 'transferring'),
])
def test_resume_uses_idempotent_stage_boundary(delivery, state, target):
    _conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    engine.store.set_fields(task['id'], state=state)
    engine.store.hold_delivery_task(task['id'], 'delivery_maintenance_hold')
    assert engine.retry_task(task['id'])['state'] == target


def test_compatible_maintenance_runtime_prevents_capture_and_resume(delivery, monkeypatch):
    conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    monkeypatch.setenv('MEDIAAUTO_ASSET_DELIVERY_HOLD', 'true')
    held_runtime = PipelineEngine(
        conn, engine.subscription_repo, engine.drive_repo, engine.config, engine.tmdb, engine.notify,
    )
    with pytest.raises(DeliveryContextError, match='delivery_maintenance_hold'):
        held_runtime._capture_delivery_context(subscription, 0, 0)
    asyncio.run(held_runtime.process(task))
    current = held_runtime.store.get_task(task['id'])
    assert current['state'] == task['state']
    assert current['delivery_hold_reason'] == 'delivery_maintenance_hold'
    with pytest.raises(ValueError, match='新交付流程维护中'):
        held_runtime.retry_task(task['id'])
    asyncio.run(held_runtime.process(task))
    assert held_runtime.store.get_task(task['id'])['delivery_held_at'] == current['delivery_held_at']


def test_hold_and_event_are_atomic_and_terminal_tasks_stay_terminal(delivery):
    conn, engine, _root, subscription = delivery
    task, _ = engine.store.create_task(subscription)
    with conn:
        conn.execute("""CREATE TRIGGER reject_hold_event BEFORE INSERT ON pipeline_event
                     WHEN NEW.stage='asset_delivery' BEGIN SELECT RAISE(ABORT,'event unavailable'); END""")
    with pytest.raises(Exception, match='event unavailable'):
        engine.store.hold_delivery_task(task['id'], 'delivery_maintenance_hold')
    assert engine.store.get_task(task['id'])['delivery_hold_reason'] is None
    with conn:
        conn.execute('DROP TRIGGER reject_hold_event')
    engine.store.set_fields(task['id'], state='completed')
    completed = engine.store.hold_delivery_task(task['id'], 'delivery_maintenance_hold')
    assert completed['state'] == 'completed' and completed['delivery_hold_reason'] is None

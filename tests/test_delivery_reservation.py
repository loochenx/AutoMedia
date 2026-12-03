"""B2 provider-side-effect reservation tests; no network execution."""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from app.application.delivery_reservation import (
    DeliveryReservationError,
    DeliveryReservationService,
)
from app.contracts.delivery_reservation import ReconciliationEvidence, ReservationRequest
from app.migrations import v79_delivery_reservation


NOW = datetime(2026, 10, 17, 0, 0, tzinfo=timezone.utc)
SOURCE_A = hashlib.sha256(b"source-a").hexdigest()
SOURCE_B = hashlib.sha256(b"source-b").hexdigest()


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def base_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE schema_migration(version TEXT PRIMARY KEY,applied_at TEXT NOT NULL);
        CREATE TABLE asset_root(id TEXT PRIMARY KEY,binding_version INTEGER NOT NULL);
        CREATE TABLE subscription(id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,
                                  archived_at TEXT,season INTEGER,start_episode INTEGER,reconcile_token TEXT);
        CREATE TABLE pipeline_task(
            id TEXT PRIMARY KEY,subscription_id TEXT NOT NULL,tmdb_id INTEGER NOT NULL,
            media_kind TEXT NOT NULL,season INTEGER NOT NULL,episode INTEGER NOT NULL,
            state TEXT NOT NULL,completion_policy TEXT NOT NULL,updated_at TEXT NOT NULL,
            failure_stage TEXT,failure_code TEXT,failure_detail TEXT,
            retryable INTEGER NOT NULL DEFAULT 0,lease_until TEXT,next_run_at TEXT,
            delivery_hold_reason TEXT,delivery_held_at TEXT
        );
        CREATE TABLE pipeline_event(
            id TEXT PRIMARY KEY,task_id TEXT,subscription_id TEXT,stage TEXT NOT NULL,
            from_state TEXT,to_state TEXT,level TEXT NOT NULL,detail TEXT,created_at TEXT NOT NULL
        );
        CREATE TABLE transfer_job(
            id TEXT PRIMARY KEY,url_hash TEXT NOT NULL,share_hash TEXT,drive_id TEXT NOT NULL,
            state TEXT NOT NULL,receive_phase TEXT NOT NULL,failure_code TEXT,
            provider_code TEXT,
            provider_receive_id TEXT,provider_file_refs_json TEXT,
            discovered_files_json TEXT,submit_result_json TEXT
        );
        CREATE TABLE transfer_job_task(
            transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
            task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
            PRIMARY KEY(transfer_job_id,task_id)
        );
        CREATE TABLE legacy_business(value TEXT NOT NULL);
        INSERT INTO legacy_business VALUES ('preserved');
    """)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    # These protocol tests construct the v79 schema. Identity proof consumption
    # is exercised with a complete schema in test_episode_identity_context.
    monkeypatch.setattr("app.services.episode_identity.permit.task_identity_context", lambda conn, task_id: None)
    from app.migrations.v117_episode_identity_cutover import create_review_tables
    db_path = tmp_path / "reservation.sqlite"
    conn = connect(db_path)
    with conn:
        base_schema(conn)
        v79_delivery_reservation.apply(conn)
        conn.execute("INSERT INTO asset_root VALUES ('root-a',3)")
        create_review_tables(conn)
    yield conn, db_path
    conn.close()


def add_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    subscription_id: str | None = None,
    episode: int = 1,
    policy: str = "asset_delivery_v1",
) -> None:
    with conn:
        conn.execute("INSERT OR IGNORE INTO subscription VALUES (?,1,NULL,1,1,NULL)",
                     (subscription_id or f"sub-{task_id}",))
        conn.execute(
            """INSERT INTO pipeline_task
               (id,subscription_id,tmdb_id,media_kind,season,episode,state,
                completion_policy,updated_at)
               VALUES (?,?,42,'tv',1,?,'pending_transfer',?,?)""",
            (task_id, subscription_id or f"sub-{task_id}", episode, policy, NOW.isoformat()),
        )


def request(
    task_id: str,
    *,
    source: str = SOURCE_A,
    episode: int = 1,
    version_intent: str = "default",
) -> ReservationRequest:
    return ReservationRequest(
        task_id=task_id, root_id="root-a", binding_version=3, drive_id="drive-a",
        media_kind="tv", tmdb_id=42, season=1, episode=episode,
        source_sha256=source, version_intent=version_intent,
    )


def add_transfer(
    conn: sqlite3.Connection,
    transfer_id: str,
    task_ids: list[str],
    *,
    source: str = SOURCE_A,
    state: str = "pending",
    receive_phase: str = "submitted",
) -> None:
    with conn:
        conn.execute(
            """INSERT INTO transfer_job
               (id,url_hash,share_hash,drive_id,state,receive_phase)
               VALUES (?,?,?,?,?,?)""",
            (transfer_id, source, source, "drive-a", state, receive_phase),
        )
        conn.executemany(
            "INSERT INTO transfer_job_task VALUES (?,?)",
            [(transfer_id, task_id) for task_id in task_ids],
        )


def test_v79_migration_is_additive_and_atomic(tmp_path):
    success = connect(tmp_path / "success.sqlite")
    with success:
        base_schema(success)
        success.execute(
            """INSERT INTO pipeline_task
               (id,subscription_id,tmdb_id,media_kind,season,episode,state,
                completion_policy,updated_at)
               VALUES ('legacy','sub',1,'tv',1,1,'pending_transfer','legacy_dual',?)""",
            (NOW.isoformat(),),
        )
        v79_delivery_reservation.apply(success)
    row = success.execute(
        "SELECT state,completion_policy,delivery_reservation_id FROM pipeline_task",
    ).fetchone()
    assert tuple(row) == ("pending_transfer", "legacy_dual", None)
    assert success.execute("SELECT value FROM legacy_business").fetchone()[0] == "preserved"
    success.close()

    failed = connect(tmp_path / "failed.sqlite")
    with failed:
        base_schema(failed)
        failed.execute("CREATE TABLE delivery_reservation_claim(sentinel TEXT)")
    before = failed.execute("SELECT sql FROM sqlite_master WHERE name='pipeline_task'").fetchone()[0]
    failed.execute("BEGIN")
    with pytest.raises(sqlite3.OperationalError):
        v79_delivery_reservation.apply(failed)
    failed.rollback()
    assert failed.execute("SELECT sql FROM sqlite_master WHERE name='pipeline_task'").fetchone()[0] == before
    assert failed.execute("SELECT value FROM legacy_business").fetchone()[0] == "preserved"
    assert not failed.execute(
        "SELECT 1 FROM sqlite_master WHERE name='delivery_reservation'",
    ).fetchone()
    failed.close()


def test_two_connections_and_different_sources_share_one_default_reservation(setup):
    conn, db_path = setup
    add_task(conn, "task-a", subscription_id="sub-a")
    add_task(conn, "task-b", subscription_id="sub-b")
    barrier = Barrier(2)

    def reserve_one(task_id: str, source: str):
        worker = connect(db_path)
        try:
            barrier.wait()
            return DeliveryReservationService(worker).reserve(
                request(task_id, source=source), now=NOW,
            )
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(reserve_one, "task-a", SOURCE_A),
            pool.submit(reserve_one, "task-b", SOURCE_B),
        ]
        decisions = [future.result() for future in futures]
    assert len({item.reservation.id for item in decisions}) == 1
    assert {item.action for item in decisions} == {"create_transfer", "wait_owner"}
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation_claim").fetchone()[0] == 2
    assert {row[0] for row in conn.execute(
        "SELECT source_sha256 FROM delivery_reservation_claim",
    )} == {SOURCE_A, SOURCE_B}


def test_new_version_requires_explicit_uuid_and_does_not_replace_default(setup):
    conn, _db = setup
    add_task(conn, "task-default")
    add_task(conn, "task-version")
    service = DeliveryReservationService(conn)
    default = service.reserve(request("task-default"), now=NOW)
    with pytest.raises(DeliveryReservationError, match="reservation_version_intent_invalid"):
        service.reserve(
            request("task-version", version_intent="replacement:source-b"), now=NOW,
        )
    explicit = service.reserve(
        request("task-version", version_intent=f"explicit:{uuid4()}"), now=NOW,
    )
    assert explicit.reservation.id != default.reservation.id
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation").fetchone()[0] == 2


def test_submit_authorization_is_single_use_and_expired_lease_requires_recovery(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    bound = service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    assert bound.action == "authorize_submit"
    first = service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-1",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    assert first.action == "submit_once"
    assert first.reservation.submit_attempt_count == 1
    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "transferring"
    assert conn.execute(
        "SELECT state FROM transfer_job WHERE id='transfer-a'",
    ).fetchone()[0] == "submitting"

    restarted = DeliveryReservationService(connect(setup[1]))
    try:
        retry = restarted.authorize_submit(
            reserved.reservation.id, "task-a", "worker-2",
            lease_until=NOW + timedelta(minutes=11), now=NOW + timedelta(minutes=10),
        )
        assert retry.action == "recover_required"
        assert retry.reservation.submit_attempt_count == 1
        assert restarted.status(reserved.reservation.id, "task-a").action == "recover_required"
    finally:
        restarted.conn.close()


def test_uncertain_and_duplicate_callbacks_never_reauthorize_submit(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-1",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    with conn:
        conn.execute("UPDATE transfer_job SET state='submitting' WHERE id='transfer-a'")
    callback = str(uuid4())
    first = service.record_outcome(
        reserved.reservation.id, "transfer-a", callback, "uncertain", now=NOW,
    )
    duplicate = service.record_outcome(
        reserved.reservation.id, "transfer-a", callback, "uncertain", now=NOW,
    )
    assert first.action == duplicate.action == "recover_required"
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation_callback").fetchone()[0] == 1
    with pytest.raises(DeliveryReservationError, match="reservation_callback_conflict"):
        service.record_outcome(
            reserved.reservation.id, "transfer-a", callback, "accepted", now=NOW,
        )
    accepted = service.record_outcome(
        reserved.reservation.id, "transfer-a", str(uuid4()), "accepted", now=NOW,
    )
    assert accepted.action == "await_transfer"
    with conn:
        conn.execute(
            "UPDATE transfer_job SET state='completed',receive_phase='completed' WHERE id='transfer-a'",
        )
    completed = service.record_outcome(
        reserved.reservation.id, "transfer-a", str(uuid4()), "completed", now=NOW,
    )
    assert completed.action == "completed"
    retry = service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-2",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    assert retry.action == "completed" and retry.reservation.submit_attempt_count == 1


def test_cancelling_owner_rotates_claim_without_deleting_transfer_or_reservation(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    add_task(conn, "task-b")
    service = DeliveryReservationService(conn)
    first = service.reserve(request("task-a"), now=NOW)
    service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    cancelled = service.cancel_claim(first.reservation.id, "task-a", now=NOW)
    assert cancelled.action == "wait_owner"
    assert service.status(first.reservation.id, "task-b").action == "create_transfer"
    add_transfer(conn, "transfer-a", ["task-a", "task-b"])
    service.bind_transfer(first.reservation.id, "task-b", "transfer-a", now=NOW)
    assert service.cancel_claim(first.reservation.id, "task-b", now=NOW).action == "no_active_claims"
    restored = service.reserve(request("task-a"), now=NOW + timedelta(seconds=1))
    assert restored.reservation.id == first.reservation.id
    assert restored.action == "authorize_submit"
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 1


def test_paused_owner_releases_unsubmitted_reservation_to_another_subscription(setup):
    conn, _db = setup
    add_task(conn, "task-a", subscription_id="sub-a")
    add_task(conn, "task-b", subscription_id="sub-b")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "original-transfer", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "original-transfer", now=NOW)

    with conn:
        conn.execute("UPDATE subscription SET enabled=0 WHERE id='sub-a'")
    successor = service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    assert successor.action == "create_transfer"
    assert successor.reservation.id == reserved.reservation.id
    assert successor.reservation.chosen_source_sha256 == SOURCE_B
    assert successor.reservation.submit_attempt_count == 0
    assert conn.execute("SELECT state FROM transfer_job WHERE id='original-transfer'").fetchone()[0] == "pending"


def test_one_shared_transfer_has_only_one_submit_leader_across_episode_reservations(setup):
    conn, db_path = setup
    add_task(conn, "task-e1", episode=1)
    add_task(conn, "task-e2", episode=2)
    service = DeliveryReservationService(conn)
    e1 = service.reserve(request("task-e1", episode=1), now=NOW)
    e2 = service.reserve(request("task-e2", episode=2), now=NOW)
    add_transfer(conn, "season-pack", ["task-e1", "task-e2"])
    service.bind_transfer(e1.reservation.id, "task-e1", "season-pack", now=NOW)
    service.bind_transfer(e2.reservation.id, "task-e2", "season-pack", now=NOW)
    barrier = Barrier(2)

    def authorize(reservation_id: str, task_id: str, worker_id: str):
        worker = connect(db_path)
        try:
            barrier.wait()
            return DeliveryReservationService(worker).authorize_submit(
                reservation_id, task_id, worker_id,
                lease_until=NOW + timedelta(minutes=5), now=NOW,
            )
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(authorize, e1.reservation.id, "task-e1", "worker-e1"),
            pool.submit(authorize, e2.reservation.id, "task-e2", "worker-e2"),
        ]
        decisions = [future.result() for future in futures]
    assert {item.action for item in decisions} == {"submit_once", "wait_shared_transfer"}
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 1
    assert sum(service.get(item.reservation.id).submit_attempt_count for item in decisions) == 1


def test_completed_transfer_fact_survives_cancellation_and_rejoin(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(
        conn, "transfer-a", ["task-a"], state="completed", receive_phase="completed",
    )
    completed = service.bind_transfer(
        reserved.reservation.id, "task-a", "transfer-a", now=NOW,
    )
    assert completed.action == "completed"
    assert service.cancel_claim(reserved.reservation.id, "task-a", now=NOW).action == "completed"
    rejoined = service.reserve(request("task-a"), now=NOW + timedelta(seconds=1))
    assert rejoined.action == "completed"
    assert conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "completed"


def test_terminal_failure_no_effect_resolution_is_audited_but_not_released(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    add_task(conn, "task-b")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a", "task-b"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-1",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    with conn:
        conn.execute(
            """UPDATE transfer_job SET state='failed',receive_phase='failed',
               failure_code='provider_unconfirmed' WHERE id='transfer-a'""",
        )
    service.record_outcome(
        reserved.reservation.id, "transfer-a", str(uuid4()), "failed", now=NOW,
    )
    resolution = service.resolve_no_effect(
        reserved.reservation.id, "transfer-a",
        ReconciliationEvidence(
            resolver="operator-1", evidence_kind="provider_status",
            evidence_ref="provider-audit-123", failure_code="provider_unconfirmed",
            observed_at=NOW,
        ),
        now=NOW,
    )
    assert resolution.outcome == "manual_review"
    assert resolution.reason == "failure_code_not_proven_no_effect"
    joined = service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    assert joined.reservation.id == reserved.reservation.id
    assert joined.action == "manual_review"
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation_resolution").fetchone()[0] == 1
    assert service.get(reserved.reservation.id).attempt_generation == 1
    assert service.get(reserved.reservation.id).submit_attempt_count == 1


def test_old_policy_and_task_claim_changes_fail_closed(setup):
    conn, _db = setup
    add_task(conn, "legacy", policy="legacy_dual")
    with pytest.raises(DeliveryReservationError, match="reservation_policy_not_enabled"):
        DeliveryReservationService(conn).reserve(request("legacy"), now=NOW)
    assert tuple(conn.execute(
        "SELECT completion_policy,delivery_reservation_id FROM pipeline_task WHERE id='legacy'",
    ).fetchone()) == ("legacy_dual", None)


def test_cancel_task_claim_before_authorization_is_atomic_and_keeps_shared_transfer(setup):
    conn, _db = setup
    add_task(conn, "task-a", subscription_id="sub-a")
    add_task(conn, "task-b", subscription_id="sub-b")
    service = DeliveryReservationService(conn)
    first = service.reserve(request("task-a"), now=NOW)
    service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    add_transfer(conn, "shared-transfer", ["task-a", "task-b"])
    service.bind_transfer(
        first.reservation.id, "task-a", "shared-transfer", now=NOW,
    )
    with conn:
        conn.execute(
            """UPDATE pipeline_task SET lease_until=?,next_run_at=?,failure_code='old',
               failure_detail='old detail',failure_stage='transfer',retryable=1
               WHERE id='task-a'""",
            ((NOW + timedelta(minutes=1)).isoformat(), NOW.isoformat()),
        )

    decision = service.cancel_task_claim("task-a", now=NOW)

    assert decision.reservation.owner_task_id == "task-b"
    task = conn.execute("SELECT * FROM pipeline_task WHERE id='task-a'").fetchone()
    assert task["state"] == "cancelled"
    assert all(task[key] is None for key in (
        "lease_until", "next_run_at", "failure_stage", "failure_code", "failure_detail",
    ))
    assert task["retryable"] == 0
    assert {row["task_id"]: row["state"] for row in conn.execute(
        "SELECT task_id,state FROM delivery_reservation_claim ORDER BY task_id",
    )} == {"task-a": "cancelled", "task-b": "active"}
    assert tuple(conn.execute(
        "SELECT state,receive_phase FROM transfer_job WHERE id='shared-transfer'",
    ).fetchone()) == ("pending", "submitted")
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 0
    event = conn.execute(
        "SELECT * FROM pipeline_event WHERE task_id='task-a'",
    ).fetchone()
    assert (event["stage"], event["from_state"], event["to_state"], event["level"]) == (
        "cancel", "pending_transfer", "cancelled", "info",
    )


def test_cancel_task_claim_rejects_consumed_submit_permit(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-a",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )

    with pytest.raises(
        DeliveryReservationError, match="reservation_task_cancel_unsafe",
    ):
        service.cancel_task_claim("task-a", now=NOW)
    assert conn.execute(
        "SELECT COUNT(*) FROM pipeline_event WHERE task_id='task-a' AND stage='cancel'",
    ).fetchone()[0] == 0
    reservation = service.get(reserved.reservation.id)
    assert reservation.submit_attempt_count == 1
    assert reservation.phase == "reconcile_required"
    assert conn.execute(
        "SELECT state FROM delivery_reservation_claim WHERE task_id='task-a'",
    ).fetchone()[0] == "active"
    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "transferring"
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 1


def _fail_authorized_receive(
    conn: sqlite3.Connection,
    service: DeliveryReservationService,
    reservation_id: str,
    *,
    remote_id: str | None = None,
) -> None:
    with conn:
        conn.execute(
            """UPDATE transfer_job
               SET state='failed',receive_phase='failed',
                   failure_code='share_receive_rejected',provider_code='4200045',
                   provider_receive_id=? WHERE id='transfer-a'""",
            (remote_id,),
        )
        conn.execute(
            """UPDATE pipeline_task
               SET state='failed',failure_stage='transfer',
                   failure_code='share_receive_rejected',retryable=1
               WHERE id='task-a'""",
        )
    service.record_outcome(
        reservation_id, "transfer-a", str(uuid4()), "failed", now=NOW,
    )


def test_explicit_retry_rotates_only_a_proven_no_effect_rejection(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-a",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    _fail_authorized_receive(conn, service, reserved.reservation.id)

    retry = service.prepare_confirmed_no_effect_retry("task-a", now=NOW)
    assert retry.action == "create_transfer"
    assert retry.reservation.attempt_generation == 2
    assert retry.reservation.submit_attempt_count == 0
    assert retry.reservation.transfer_job_id is None

    # A crash after rotation but before the task transition is harmless and
    # repeating the user's retry does not consume another generation.
    repeated = service.prepare_confirmed_no_effect_retry("task-a", now=NOW)
    assert repeated.reservation.attempt_generation == 2
    with conn:
        conn.execute("UPDATE pipeline_task SET state='pending_transfer' WHERE id='task-a'")
    changed = service.reserve(request("task-a", source=SOURCE_B), now=NOW)
    assert changed.action == "create_transfer"
    assert changed.reservation.chosen_source_sha256 == SOURCE_B
    assert conn.execute(
        "SELECT source_sha256 FROM delivery_reservation_claim WHERE task_id='task-a'",
    ).fetchone()[0] == SOURCE_B


def test_retry_and_cancel_reject_contradictory_remote_identity(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-a",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    _fail_authorized_receive(
        conn, service, reserved.reservation.id, remote_id="remote-task-a",
    )

    with pytest.raises(DeliveryReservationError, match="reservation_retry_unsafe"):
        service.prepare_confirmed_no_effect_retry("task-a", now=NOW)
    with pytest.raises(DeliveryReservationError, match="reservation_task_cancel_unsafe"):
        service.cancel_task_claim("task-a", now=NOW)
    assert service.get(reserved.reservation.id).attempt_generation == 1


def test_cancel_proven_no_effect_failure_keeps_transfer_history(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        reserved.reservation.id, "task-a", "worker-a",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    _fail_authorized_receive(conn, service, reserved.reservation.id)

    assert service.can_cancel_task_claim("task-a") is True
    service.cancel_task_claim("task-a", now=NOW)
    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "cancelled"
    assert conn.execute(
        "SELECT state FROM delivery_reservation_claim WHERE task_id='task-a'",
    ).fetchone()[0] == "cancelled"
    assert conn.execute(
        "SELECT state FROM transfer_job WHERE id='transfer-a'",
    ).fetchone()[0] == "failed"
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard WHERE transfer_job_id='transfer-a'",
    ).fetchone()[0] == 1


def test_shared_retry_keeps_one_owner_and_old_callback_cannot_reclose_generation(setup):
    conn, _db = setup
    add_task(conn, "task-a", subscription_id="sub-a")
    add_task(conn, "task-b", subscription_id="sub-b")
    service = DeliveryReservationService(conn)
    first = service.reserve(request("task-a"), now=NOW)
    joined = service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    assert joined.reservation.id == first.reservation.id
    add_transfer(conn, "transfer-a", ["task-a", "task-b"])
    service.bind_transfer(first.reservation.id, "task-a", "transfer-a", now=NOW)
    service.authorize_submit(
        first.reservation.id, "task-a", "worker-a",
        lease_until=NOW + timedelta(minutes=5), now=NOW,
    )
    with conn:
        conn.execute(
            """UPDATE transfer_job SET state='failed',receive_phase='failed',
                   failure_code='share_receive_rejected',provider_code='4200045'
               WHERE id='transfer-a'""",
        )
        conn.execute(
            """UPDATE pipeline_task SET state='failed',failure_stage='transfer',
                   failure_code='share_receive_rejected',retryable=1
               WHERE id IN ('task-a','task-b')""",
        )
    service.record_outcome(
        first.reservation.id, "transfer-a", str(uuid4()), "failed", now=NOW,
    )

    rotated = service.prepare_confirmed_no_effect_retry("task-b", now=NOW)
    repeated = service.prepare_confirmed_no_effect_retry("task-a", now=NOW)
    assert rotated.reservation.owner_task_id == "task-b"
    assert rotated.reservation.chosen_source_sha256 == SOURCE_B
    assert repeated.reservation.owner_task_id == "task-b"
    assert repeated.reservation.attempt_generation == 2
    with pytest.raises(DeliveryReservationError, match="reservation_transfer_conflict"):
        service.record_outcome(
            first.reservation.id, "transfer-a", str(uuid4()), "failed", now=NOW,
        )

    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state='pending_transfer' WHERE id IN ('task-a','task-b')",
        )
    owner = service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    follower = service.reserve(request("task-a"), now=NOW)
    assert owner.action == "create_transfer"
    assert follower.action == "wait_owner"


def test_authorize_submit_rolls_back_permit_and_states_when_task_transition_fails(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    with conn:
        conn.execute(
            """CREATE TRIGGER reject_submit_task
               BEFORE UPDATE OF state ON pipeline_task
               WHEN NEW.state='transferring'
               BEGIN SELECT RAISE(ABORT,'submit task blocked'); END""",
        )

    with pytest.raises(sqlite3.IntegrityError, match="submit task blocked"):
        service.authorize_submit(
            reserved.reservation.id, "task-a", "worker-a",
            lease_until=NOW + timedelta(minutes=5), now=NOW,
        )

    current = service.get(reserved.reservation.id)
    assert current.phase == "bound"
    assert current.submit_attempt_count == 0
    assert conn.execute(
        "SELECT state FROM transfer_job WHERE id='transfer-a'",
    ).fetchone()[0] == "pending"
    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "pending_transfer"
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 0


def test_authorize_submit_rejects_held_task_without_consuming_permit(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    with conn:
        conn.execute(
            """UPDATE pipeline_task SET delivery_hold_reason='maintenance',
                      delivery_held_at=? WHERE id='task-a'""",
            (NOW.isoformat(),),
        )

    with pytest.raises(DeliveryReservationError, match="reservation_task_held"):
        service.authorize_submit(
            reserved.reservation.id, "task-a", "worker-a",
            lease_until=NOW + timedelta(minutes=5), now=NOW,
        )

    current = service.get(reserved.reservation.id)
    assert current.phase == "bound" and current.submit_attempt_count == 0
    assert conn.execute(
        "SELECT state FROM transfer_job WHERE id='transfer-a'",
    ).fetchone()[0] == "pending"
    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "pending_transfer"
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 0


def test_cancel_task_claim_rejects_task_after_transfer_stage_started(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state='transferring' WHERE id='task-a'",
        )

    with pytest.raises(
        DeliveryReservationError, match="reservation_task_cancel_unsafe",
    ):
        service.cancel_task_claim("task-a", now=NOW)

    assert service.get(reserved.reservation.id).owner_task_id == "task-a"
    assert conn.execute(
        "SELECT state FROM delivery_reservation_claim WHERE task_id='task-a'",
    ).fetchone()[0] == "active"
    assert conn.execute(
        "SELECT COUNT(*) FROM pipeline_event WHERE task_id='task-a'",
    ).fetchone()[0] == 0


def test_cancel_task_claim_rejects_submitting_transfer_even_if_task_state_is_stale(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    add_transfer(conn, "transfer-a", ["task-a"])
    service.bind_transfer(reserved.reservation.id, "task-a", "transfer-a", now=NOW)
    with conn:
        conn.execute(
            "UPDATE transfer_job SET state='submitting' WHERE id='transfer-a'",
        )

    with pytest.raises(
        DeliveryReservationError, match="reservation_task_cancel_unsafe",
    ):
        service.cancel_task_claim("task-a", now=NOW)

    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "pending_transfer"
    assert conn.execute(
        "SELECT state FROM delivery_reservation_claim WHERE task_id='task-a'",
    ).fetchone()[0] == "active"


def test_cancel_task_claim_rolls_back_claim_owner_and_task_when_event_fails(setup):
    conn, _db = setup
    add_task(conn, "task-a")
    add_task(conn, "task-b")
    service = DeliveryReservationService(conn)
    reserved = service.reserve(request("task-a"), now=NOW)
    service.reserve(request("task-b", source=SOURCE_B), now=NOW)
    with conn:
        conn.execute(
            """CREATE TRIGGER reject_cancel_event
               BEFORE INSERT ON pipeline_event WHEN NEW.stage='cancel'
               BEGIN SELECT RAISE(ABORT,'cancel event blocked'); END""",
        )

    with pytest.raises(sqlite3.IntegrityError, match="cancel event blocked"):
        service.cancel_task_claim("task-a", now=NOW)

    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE id='task-a'",
    ).fetchone()[0] == "pending_transfer"
    assert {row["task_id"]: row["state"] for row in conn.execute(
        "SELECT task_id,state FROM delivery_reservation_claim ORDER BY task_id",
    )} == {"task-a": "active", "task-b": "active"}
    assert service.get(reserved.reservation.id).owner_task_id == "task-a"
    assert conn.execute("SELECT COUNT(*) FROM pipeline_event").fetchone()[0] == 0

def _cross_number_reservations(conn):
    from dataclasses import replace

    from app.contracts.episode_identity import NativeCoordinate
    from app.migrations import v95_episode_identity
    from app.services.episode_identity import EpisodeIdentityStore

    conn.execute("BEGIN")
    v95_episode_identity.apply(conn)
    store = EpisodeIdentityStore(conn)
    series = store.register_series(42)
    episode_id = store.register_native(NativeCoordinate(42, 1, 54))
    stamp = datetime.now(timezone.utc).isoformat()
    # Fixture models a previously confirmed manual cross-title association.
    conn.execute("INSERT INTO episode_external_series VALUES (43,?,'manual',?)", (series, stamp))
    conn.execute(
        "INSERT INTO episode_external_alias VALUES (43,2,1,NULL,?,'active','manual',?)",
        (episode_id, stamp),
    )
    store.publish(series, 0, [], manifest={}, fetched_at=stamp)
    conn.commit()

    add_task(conn, "continuous", episode=54)
    add_task(conn, "seasonal")
    add_task(conn, "different-intent")
    with conn:
        conn.execute("UPDATE pipeline_task SET tmdb_id=43,season=2 WHERE id!='continuous'")
        conn.execute("UPDATE subscription SET season=2 WHERE id!='sub-continuous'")
    service = DeliveryReservationService(conn)
    absolute = service.reserve(request("continuous", episode=54), now=NOW)
    seasonal_request = replace(request("seasonal"), tmdb_id=43, season=2)
    seasonal = service.reserve(seasonal_request, now=NOW)
    explicit = service.reserve(
        replace(seasonal_request, task_id="different-intent", version_intent=f"explicit:{uuid4()}"),
        now=NOW,
    )
    assert len({absolute.reservation.id, seasonal.reservation.id, explicit.reservation.id}) == 3
    assert {absolute.action, seasonal.action} == {"create_transfer"}
    return store, absolute, seasonal, explicit


def test_episode_audit_detects_existing_cross_number_reservations_without_mutation(setup, capsys):
    import json

    from tools.episode_identity_audit import main

    conn, db_path = setup
    store, absolute, seasonal, explicit = _cross_number_reservations(conn)
    before = tuple(conn.iterdump())

    assert main([str(db_path), '--tmdb-id', '43']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['reservation_count'] == 3
    assert report['counts_by_status'] == {'resolved': 3}
    assert len(report['overlap_candidates']) == 1
    overlap = report['overlap_candidates'][0]
    assert set(overlap['case_ids']) == {absolute.reservation.id, seasonal.reservation.id}
    assert overlap['output'] == {'tmdb_id': 42, 'season': 1, 'episode': 54}
    assert overlap['bound_transfer_count'] == overlap['submitted_reservation_count'] == 0
    rows = {row['id']: row for row in report['cases']}
    assert rows[absolute.reservation.id]['delivery_scope'] != rows[explicit.reservation.id]['delivery_scope']
    assert rows[absolute.reservation.id]['reservation_phase'] == 'reserved'
    assert 'drive-a' not in json.dumps(report)
    assert 'root-a' not in json.dumps(report)
    assert tuple(conn.iterdump()) == before


def test_episode_audit_unknown_tmdb_is_not_an_empty_success(tmp_path):
    from tools.episode_identity_audit import audit_existing_reservations

    db = tmp_path / 'empty.sqlite'
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE episode_external_series(tmdb_id INTEGER,series_id TEXT)")
    with pytest.raises(ValueError, match='not linked'):
        audit_existing_reservations(db, 42)

def test_two_cross_number_workers_can_consume_only_one_submit_permit(setup):
    conn, db_path = setup
    store, absolute, seasonal, _explicit = _cross_number_reservations(conn)
    service = DeliveryReservationService(conn)
    reservations = {
        "continuous": absolute.reservation.id,
        "seasonal": seasonal.reservation.id,
    }
    for task, rid in reservations.items():
        add_transfer(conn, task, [task])
        service.bind_transfer(rid, task, task, now=NOW)
    barrier = Barrier(2)

    def authorize(task: str) -> tuple[str, str]:
        worker = connect(db_path)
        try:
            barrier.wait(timeout=5)
            decision = DeliveryReservationService(worker).authorize_submit(
                reservations[task], task, "worker", lease_until=NOW+timedelta(minutes=5), now=NOW,
            )
            return task, decision.action
        except DeliveryReservationError as exc:
            return task, exc.code
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = dict(pool.map(authorize, reservations))
    blocked = "identity_equivalent_reservation_requires_reconciliation"
    assert set(outcomes.values()) == {"submit_once", blocked}
    winner = next(task for task, result in outcomes.items() if result == "submit_once")
    loser = next(task for task, result in outcomes.items() if result == blocked)
    assert [tuple(row) for row in conn.execute(
        "SELECT transfer_job_id,leader_reservation_id FROM delivery_transfer_submit_guard",
    )] == [(winner, reservations[winner])]
    assert tuple(conn.execute(
        "SELECT phase,submit_attempt_count FROM delivery_reservation WHERE id=?",
        (reservations[loser],),
    ).fetchone()) == ("bound", 0)
    assert tuple(conn.execute(
        "SELECT p.state,t.state FROM pipeline_task p JOIN transfer_job t ON t.id=p.id WHERE p.id=?",
        (loser,),
    ).fetchone()) == ("pending_transfer", "pending")
    assert DeliveryReservationService.requires_manual_reconciliation({
        "delivery_reservation_id": reservations[loser], "failure_stage": "transfer",
        "failure_code": blocked,
    })


@pytest.mark.parametrize("independent", ["explicit_version", "withdrawn_alias", "different_bound_policy"])
def test_episode_overlap_does_not_block_independent_requests(setup, independent):
    conn, _db = setup
    _store, absolute, seasonal, explicit = _cross_number_reservations(conn)
    service = DeliveryReservationService(conn)
    if independent == "explicit_version":
        second, second_task = explicit, "different-intent"
    else:
        with conn:
            if independent == "withdrawn_alias":
                conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=43")
            else:
                episode_id = conn.execute("SELECT episode_id FROM episode_external_alias LIMIT 1").fetchone()[0]
                conn.executemany(
                    "INSERT INTO episode_reservation_binding VALUES(?,?,?,?)",
                    [(absolute.reservation.id, episode_id, "frozen-scope", "policy-a"),
                     (seasonal.reservation.id, episode_id, "frozen-scope", "policy-b")],
                )
        second, second_task = seasonal, "seasonal"
    for decision, task in ((absolute, "continuous"), (second, second_task)):
        add_transfer(conn, task, [task])
        service.bind_transfer(decision.reservation.id, task, task, now=NOW)
        assert service.authorize_submit(
            decision.reservation.id, task, "worker", lease_until=NOW+timedelta(minutes=5), now=NOW,
        ).action == "submit_once"
    assert conn.execute("SELECT count(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 2


@pytest.mark.parametrize(("transfer_state", "receive_id"), [
    ("submitting", None), ("transferring", None), ("completed", None), ("failed", "recorded-receipt"),
])
def test_cross_number_guard_observes_legacy_transfer_progress(setup, transfer_state, receive_id):
    conn, _ = setup
    _, absolute, seasonal, _ = _cross_number_reservations(conn)
    service = DeliveryReservationService(conn)
    for task, reservation in (("continuous", absolute.reservation), ("seasonal", seasonal.reservation)):
        add_transfer(conn, task, [task])
        service.bind_transfer(reservation.id, task, task, now=NOW)
    # The shared transfer advanced without this legacy reservation consuming a permit.
    with conn:
        conn.execute("UPDATE transfer_job SET state=?,provider_receive_id=? WHERE id='continuous'",
                     (transfer_state, receive_id))
    with pytest.raises(DeliveryReservationError, match="identity_equivalent_reservation_requires_reconciliation"):
        service.authorize_submit(seasonal.reservation.id, "seasonal", "worker",
                                 lease_until=NOW + timedelta(minutes=5), now=NOW)
    assert conn.execute("SELECT count(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    assert service.get(seasonal.reservation.id).submit_attempt_count == 0

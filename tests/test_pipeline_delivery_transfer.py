"""R3 transfer reservation integration tests with fake provider clients only."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.delivery_reservation import DeliveryReservationService
from app.application.pipeline_delivery_context import DeliveryContextError
from app.config import AppConfig, AppPaths
from app.contracts.delivery_reservation import ReservationRequest
from app.db import CloudDriveRepo, Database,  SubscriptionRepo
from app.domain import TaskState, resource_share_hash
from app.pipeline_store import iso
from app.services.pipeline import PipelineEngine
from app.services.pan115 import Pan115ShareReceiveRejectedError, Pan115ShareUncertainError


def _engine(tmp_path):
    AppPaths.ROOT = tmp_path
    AppPaths.DB = tmp_path / "automedia.sqlite"
    AppPaths.CONFIG = tmp_path / "config.json"
    AppPaths.SECRETS = tmp_path / "secrets.json"
    AppPaths.SESSION_KEY = tmp_path / ".session-key"
    AppPaths.STRM_KEY = tmp_path / ".strm-signing-key"
    AppPaths.TELEGRAM_SESSION = tmp_path / "telegram.session.enc"
    AppPaths.LOGS = tmp_path / "logs"
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    engine = PipelineEngine(
        conn, SubscriptionRepo(conn), CloudDriveRepo(conn), AppConfig(
            tempDir="/incoming", targetDir="/Media",
            localMediaRoot=str(tmp_path / "media"),
            redirectBaseURL="https://media.example.com",
        ),
        None, SimpleNamespace(send=AsyncMock()),
    )
    with conn:
        conn.execute(
            """INSERT INTO asset_root
               (id,path,marker_sha256,device,inode,binding_version,health,
                registered_at,updated_at)
               VALUES ('root-a',?, ?,1,2,3,'healthy',?,?)""",
            (str(tmp_path / "media"), "a" * 64, iso(), iso()),
        )
    engine.drive_repo.add({"id": "drive-a", "name": "115 fixture", "kind": "pan115"})
    engine.store.delivery_context_factory = None
    return conn, engine


def _context(*, episode: int = 0, generation: str = "stable"):
    return SimpleNamespace(
        root_id="root-a", binding_version=3, drive_id="drive-a",
        temp_root="/incoming", transfer_target_dir="/incoming/Test {tmdb-901}",
        local_root="/local", cloud_root="/Media", version_intent="default",
        generation=generation, tmdb_id=901, media_kind="movie",
        season=0, episode=episode,
    )


def _client(*, ensure_side_effect=None):
    return SimpleNamespace(
        ensure_dir_id=AsyncMock(
            return_value="incoming" if ensure_side_effect is None else None,
            side_effect=ensure_side_effect,
        ),
        list=AsyncMock(return_value=[]),
        share_root_file_ids=AsyncMock(return_value=["file"]),
        offload=AsyncMock(return_value={
            "type": "share", "provider_state": "pending",
            "provider_receive_id": "receive-a", "target_cid": "incoming",
            "provider_target_cid": "incoming", "provider_file_refs": [],
        }),
    )


def _ready_task(engine, identifier: str, url: str, *, tmdb_id: int = 901):
    subscription = {
        "id": identifier, "title": "测试电影", "original_title": "Test Movie",
        "tmdb_id": tmdb_id, "kind": "movie", "enabled": True,
        "start_episode": 1, "category": "电影", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.replace_candidates(task["id"], [{
        "title": "测试电影 2026 1080p", "url": url,
        "high_confidence": True, "title_matched": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    candidate = engine.store.candidates(task["id"])[0]
    engine.store.select_candidate(task["id"], candidate["id"], force=True)
    return engine.store.get_task(task["id"])


def _enable_new_policy(engine, task_id: str) -> None:
    engine.store.set_fields(
        task_id, completion_policy="asset_delivery_v1",
        frozen_cloud_root="/Media", delivery_context_json="{}",
    )


def _install_provider(monkeypatch, engine, client, context):
    monkeypatch.setattr(
        engine, "_asset_delivery_context",
        lambda task: context if task.get("completion_policy") == "asset_delivery_v1" else None,
    )
    monkeypatch.setattr(
        engine, "_drive", lambda drive_id: ({"id": drive_id, "name": "115"}, client),
    )
    monkeypatch.setattr(
        engine, "_default_drive",
        lambda: ({"id": "unused-default", "name": "115"}, client),
    )




def test_different_sources_for_one_identity_join_the_first_submit(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    first = _ready_task(engine, "new-a", "https://115cdn.com/s/source-a")
    second = _ready_task(
        engine, "new-b", "https://115cdn.com/s/source-b", tmdb_id=902,
    )
    # Model two independently created subscriptions converging on the same
    # corrected media identity.  The production subscription table prevents
    # creating duplicate active rows directly, while old/imported tasks can
    # still overlap at this durable boundary.
    engine.store.set_fields(second["id"], tmdb_id=901)
    _enable_new_policy(engine, first["id"])
    _enable_new_policy(engine, second["id"])
    client = _client()
    _install_provider(monkeypatch, engine, client, _context())

    asyncio.run(engine._submit_transfer(engine.store.get_task(first["id"])))
    asyncio.run(engine._submit_transfer(engine.store.get_task(second["id"])))

    first_after = engine.store.get_task(first["id"])
    second_after = engine.store.get_task(second["id"])
    assert client.offload.await_count == 1
    assert first_after["transfer_job_id"] == second_after["transfer_job_id"]
    assert first_after["delivery_reservation_id"] == second_after["delivery_reservation_id"]
    assert {row[0] for row in conn.execute(
        "SELECT source_sha256 FROM delivery_reservation_claim",
    )} == {
        resource_share_hash("https://115cdn.com/s/source-a"),
        resource_share_hash("https://115cdn.com/s/source-b"),
    }
    conn.close()


def test_explicit_retry_after_confirmed_receive_rejection_submits_once_again(
    monkeypatch, tmp_path,
):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "retry-rejected", "https://115cdn.com/s/retry-rejected")
    _enable_new_policy(engine, task["id"])
    accepted = {
        "type": "share", "provider_state": "pending",
        "provider_receive_id": "receive-after-retry", "target_cid": "incoming",
        "provider_target_cid": "incoming", "provider_file_refs": [],
    }
    client = _client()
    client.offload.side_effect = [
        Pan115ShareReceiveRejectedError("115 refused", "4200045"),
        accepted,
    ]
    _install_provider(monkeypatch, engine, client, _context())
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={}))

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    failed = engine.store.get_task(task["id"])
    old_transfer_id = failed["transfer_job_id"]
    assert failed["failure_code"] == "share_receive_rejected"
    assert failed["retryable"] is True

    retried = engine.retry_task(task["id"])
    reservation = DeliveryReservationService(conn).get(
        retried["delivery_reservation_id"],
    )
    assert retried["state"] == TaskState.PENDING_TRANSFER.value
    assert reservation.attempt_generation == 2
    assert reservation.submit_attempt_count == 0
    assert reservation.transfer_job_id is None

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    current = engine.store.get_task(task["id"])
    assert client.offload.await_count == 2
    assert current["transfer_job_id"] != old_transfer_id
    assert current["state"] == TaskState.TRANSFERRING.value
    assert DeliveryReservationService(conn).get(
        current["delivery_reservation_id"],
    ).submit_attempt_count == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 2
    conn.close()


def test_uncertain_receive_result_requires_manual_reconciliation(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "retry-uncertain", "https://115cdn.com/s/retry-uncertain")
    _enable_new_policy(engine, task["id"])
    client = _client()
    client.offload.side_effect = Pan115ShareUncertainError("response contained remote evidence")
    _install_provider(monkeypatch, engine, client, _context())

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    failed = engine.store.get_task(task["id"])
    assert failed["failure_code"] == "share_unavailable_uncertain"
    assert failed["retryable"] is False
    assert "核对接收记录和目标目录" in failed["failure_detail"]
    with pytest.raises(ValueError, match="not retryable"):
        engine.retry_task(task["id"])
    assert client.offload.await_count == 1
    conn.close()


def test_post_transfer_failure_retries_without_rotating_completed_reservation(tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "organize-retry", "https://115cdn.com/s/organize-retry")
    _enable_new_policy(engine, task["id"])
    context = _context()
    service = DeliveryReservationService(conn)
    reserved = service.reserve(ReservationRequest(
        task_id=task["id"], root_id=context.root_id,
        binding_version=context.binding_version, drive_id=context.drive_id,
        media_kind="movie", tmdb_id=901, season=None, episode=None,
        source_sha256=resource_share_hash("https://115cdn.com/s/organize-retry"),
    ))
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115cdn.com/s/organize-retry",
        "drive-a", "/incoming/Test {tmdb-901}",
    )
    engine.store.update_transfer(
        transfer["id"], state="completed", receive_phase="completed",
    )
    completed = service.bind_transfer(
        reserved.reservation.id, task["id"], transfer["id"],
    )
    assert completed.reservation.phase == "completed"
    with conn:
        conn.execute(
            """UPDATE pipeline_task SET state='failed',failure_stage='organize',
                   failure_code='local_copy_failed',failure_detail='disk busy',
                   retryable=1,resume_state='pending_organize'
               WHERE id=?""",
            (task["id"],),
        )

    retried = engine.retry_task(task["id"])

    after = service.get(reserved.reservation.id)
    assert retried["state"] == TaskState.PENDING_ORGANIZE.value
    assert retried["transfer_job_id"] == transfer["id"]
    assert after.phase == "completed"
    assert after.attempt_generation == 1
    assert after.transfer_job_id == transfer["id"]
    conn.close()


def test_restart_after_authorization_never_repeats_provider_write(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "restart", "https://115cdn.com/s/restart")
    _enable_new_policy(engine, task["id"])
    client = _client()
    _install_provider(monkeypatch, engine, client, _context())
    authorize = DeliveryReservationService.authorize_submit

    def stop_after_authorization(service, *args, **kwargs):
        authorize(service, *args, **kwargs)
        raise RuntimeError("process stopped after authorization")

    monkeypatch.setattr(DeliveryReservationService, "authorize_submit", stop_after_authorization)

    with pytest.raises(RuntimeError, match="process stopped"):
        asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    reservation_id = engine.store.get_task(task["id"])["delivery_reservation_id"]
    reserved = DeliveryReservationService(conn).get(reservation_id)
    assert reserved.submit_attempt_count == 1
    assert reserved.phase == "reconcile_required"
    assert client.ensure_dir_id.await_count == 1
    assert client.offload.await_count == 0

    # A restarted worker sees the durable authorization and stops.  The
    # directory creation and offload calls are both provider writes.  Even an
    # explicit legacy retry marker must not bypass the reservation.
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.set_fields(task["id"], retry_transfer_id=transfer_id)
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    assert client.ensure_dir_id.await_count == 1
    assert client.offload.await_count == 0
    assert engine.store.get_task(task["id"])["failure_code"] == \
        "reservation_reconciliation_required"
    conn.close()


def test_cancelled_owner_rotates_without_cancelling_shared_claim(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    url = "https://115cdn.com/s/cancel-shared"
    first = _ready_task(engine, "cancel-a", url)
    second = _ready_task(
        engine, "cancel-b", url, tmdb_id=902,
    )
    engine.store.set_fields(second["id"], tmdb_id=901)
    for task in (first, second):
        _enable_new_policy(engine, task["id"])
    context = _context()
    service = DeliveryReservationService(conn)
    for task in (first, engine.store.get_task(second["id"])):
        service.reserve(ReservationRequest(
            task_id=task["id"], root_id=context.root_id,
            binding_version=context.binding_version, drive_id=context.drive_id,
            media_kind="movie", tmdb_id=901, season=None, episode=None,
            source_sha256=resource_share_hash(url),
        ))
    reservation_id = engine.store.get_task(first["id"])["delivery_reservation_id"]
    service.cancel_task_claim(first["id"])
    client = _client()
    _install_provider(monkeypatch, engine, client, context)

    asyncio.run(engine._submit_transfer(engine.store.get_task(second["id"])))

    assert client.offload.await_count == 1
    claims = conn.execute(
        "SELECT task_id,state FROM delivery_reservation_claim ORDER BY task_id",
    ).fetchall()
    assert {row["task_id"]: row["state"] for row in claims} == {
        first["id"]: "cancelled", second["id"]: "active",
    }
    assert service.get(reservation_id).owner_task_id == second["id"]
    assert engine.store.get_task(first["id"])["state"] == TaskState.CANCELLED.value
    assert engine.store.get_task(second["id"])["state"] == TaskState.TRANSFERRING.value
    assert engine.store.get_transfer(
        engine.store.get_task(second["id"])["transfer_job_id"]
    )["state"] == "transferring"
    conn.close()


def test_episode_reservations_share_one_season_pack_submit(monkeypatch, tmp_path):
    from current_pipeline import engine_for, search_episode_pack
    conn, engine = engine_for(tmp_path)
    subscription = {
        "id": "season-pack", "title": "测试剧集", "original_title": "Test Show",
        "tmdb_id": 777, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "剧集", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    with conn:
        conn.executemany("INSERT INTO tmdb_episode_cache(tmdb_id,season,episode,air_date,aired,fetched_at) VALUES (777,1,?,'2000-01-01',1,'2000-01-01')", [(1,), (2,)])
    tasks = [engine.store.create_task(subscription, 1, episode)[0] for episode in (1, 2)]
    url = "https://115cdn.com/s/season-pack"
    search_episode_pack(engine, subscription, tasks, url, "测试剧集 S01E01-E02")
    client = _client()
    monkeypatch.setattr(engine, "_drive", lambda drive_id: ({"id":drive_id},client))
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={}))

    for task in tasks:
        asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = [engine.store.get_task(task["id"]) for task in tasks]
    assert client.offload.await_count == 1
    assert len({task["transfer_job_id"] for task in current}) == 1
    assert len({task["delivery_reservation_id"] for task in current}) == 2
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 1
    conn.close()


def test_context_is_revalidated_after_the_last_await(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "context", "https://115cdn.com/s/context")
    _enable_new_policy(engine, task["id"])
    stable = _context(generation="before")
    changed = SimpleNamespace(**{**stable.__dict__, "drive_id": "drive-b"})
    reads = iter((stable, changed))
    monkeypatch.setattr(engine, "_asset_delivery_context", lambda _task: next(reads))
    client = _client()
    monkeypatch.setattr(
        engine, "_drive", lambda drive_id: ({"id": drive_id, "name": "115"}, client),
    )

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    assert client.ensure_dir_id.await_count == 0
    assert client.offload.await_count == 0
    held = engine.store.get_task(task["id"])
    assert held["state"] == TaskState.PENDING_TRANSFER.value
    assert held["delivery_hold_reason"] == "delivery_context_changed"
    assert held["failure_code"] is None
    assert conn.execute("SELECT COUNT(*) FROM delivery_reservation").fetchone()[0] == 0

    monkeypatch.setattr(engine, "_asset_delivery_context", lambda _task: stable)
    resumed = engine.retry_task(task["id"])
    assert resumed["state"] == TaskState.PENDING_TRANSFER.value
    assert resumed["delivery_hold_reason"] is None
    asyncio.run(engine._submit_transfer(resumed))
    assert client.offload.await_count == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 1
    conn.close()


def test_untyped_revalidation_error_is_nonretryable_instead_of_recoverable_hold(
    monkeypatch, tmp_path,
):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "context-error", "https://115cdn.com/s/context-error")
    _enable_new_policy(engine, task["id"])
    stable = _context()
    reads = iter((stable, ValueError("unexpected_context_error")))

    def delivery_context(_task):
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(engine, "_asset_delivery_context", delivery_context)
    client = _client()
    monkeypatch.setattr(
        engine, "_drive", lambda drive_id: ({"id": drive_id, "name": "115"}, client),
    )

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = engine.store.get_task(task["id"])
    assert current["state"] == TaskState.FAILED.value
    assert current["failure_code"] == "unexpected_context_error"
    assert current["retryable"] is False
    assert current["delivery_hold_reason"] is None
    assert client.offload.await_count == 0
    conn.close()


@pytest.mark.parametrize("rotation_window", ["ensure_dir", "snapshot"])
@pytest.mark.parametrize(
    "reason", ["delivery_binding_changed", "delivery_account_changed"],
)
def test_context_rotation_during_preparation_holds_without_consuming_permit(
    monkeypatch, tmp_path, rotation_window, reason,
):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "late-context", "https://115cdn.com/s/late-context")
    _enable_new_policy(engine, task["id"])
    stable = _context()
    rotated = False

    async def rotate_during_ensure(_target):
        nonlocal rotated
        if rotation_window == "ensure_dir":
            rotated = True
        return "incoming"

    async def rotate_during_snapshot(_target, *, strict, fresh):
        nonlocal rotated
        if rotation_window == "snapshot":
            rotated = True
        return []

    client = _client()
    client.ensure_dir_id.side_effect = rotate_during_ensure
    client.list.side_effect = rotate_during_snapshot

    def delivery_context(_task):
        if rotated:
            raise DeliveryContextError(reason)
        return stable

    monkeypatch.setattr(
        engine, "_asset_delivery_context", delivery_context,
    )
    monkeypatch.setattr(
        engine, "_drive", lambda drive_id: ({"id": drive_id, "name": "115"}, client),
    )

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = engine.store.get_task(task["id"])
    reservation = DeliveryReservationService(conn).get(
        current["delivery_reservation_id"],
    )
    assert client.ensure_dir_id.await_count == 1
    assert client.list.await_count == 1
    assert client.offload.await_count == 0
    assert reservation.submit_attempt_count == 0
    assert reservation.phase == "bound"
    assert engine.store.get_transfer(current["transfer_job_id"])["state"] == "pending"
    assert current["state"] == TaskState.PENDING_TRANSFER.value
    assert current["delivery_hold_reason"] == reason
    assert current["failure_code"] is None

    rotated = False
    client.ensure_dir_id.side_effect = None
    client.list.side_effect = None
    resumed = engine.retry_task(task["id"])
    assert resumed["state"] == TaskState.PENDING_TRANSFER.value
    assert resumed["delivery_hold_reason"] is None
    asyncio.run(engine.process(resumed))
    assert client.offload.await_count == 1
    after = DeliveryReservationService(conn).get(current["delivery_reservation_id"])
    assert after.submit_attempt_count == 1
    assert engine.store.get_transfer(current["transfer_job_id"])["state"] in {
        "submitting", "transferring",
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard",
    ).fetchone()[0] == 1
    conn.close()


def test_cancel_during_pre_submit_snapshot_does_not_consume_authorization(
    monkeypatch, tmp_path,
):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "cancel-window", "https://115cdn.com/s/cancel-window")
    _enable_new_policy(engine, task["id"])
    async def cancel_during_snapshot(_target, *, strict, fresh):
        engine.store.cancel(task["id"])
        return []

    client = _client()
    client.list.side_effect = cancel_during_snapshot
    _install_provider(monkeypatch, engine, client, _context())

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = engine.store.get_task(task["id"])
    reservation = DeliveryReservationService(conn).get(
        current["delivery_reservation_id"],
    )
    assert current["state"] == TaskState.CANCELLED.value
    assert conn.execute(
        "SELECT state FROM delivery_reservation_claim WHERE task_id=?",
        (task["id"],),
    ).fetchone()[0] == "cancelled"
    assert client.offload.await_count == 0
    assert reservation.submit_attempt_count == 0
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    conn.close()


def test_last_submit_check_blocks_inactive_claim_after_snapshot(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "inactive-claim", "https://115cdn.com/s/inactive-claim")
    _enable_new_policy(engine, task["id"])

    async def invalidate_claim_during_snapshot(_target, *, strict, fresh):
        with conn:
            conn.execute(
                """UPDATE delivery_reservation_claim SET state='cancelled'
                   WHERE task_id=?""",
                (task["id"],),
            )
        return []

    client = _client()
    client.list.side_effect = invalidate_claim_during_snapshot
    _install_provider(monkeypatch, engine, client, _context())

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = engine.store.get_task(task["id"])
    reservation = DeliveryReservationService(conn).get(
        current["delivery_reservation_id"],
    )
    assert client.offload.await_count == 0
    assert current["state"] == TaskState.FAILED.value
    assert current["failure_code"] == "reservation_owner_required"
    assert reservation.phase == "bound"
    assert reservation.submit_attempt_count == 0
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    conn.close()


def test_last_submit_check_stops_when_task_is_held_during_snapshot(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "held-window", "https://115cdn.com/s/held-window")
    _enable_new_policy(engine, task["id"])

    async def hold_during_snapshot(_target, *, strict, fresh):
        engine.store.hold_delivery_task(task["id"], "delivery_maintenance_hold")
        return []

    client = _client()
    client.list.side_effect = hold_during_snapshot
    _install_provider(monkeypatch, engine, client, _context())

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    current = engine.store.get_task(task["id"])
    reservation = DeliveryReservationService(conn).get(
        current["delivery_reservation_id"],
    )
    assert client.offload.await_count == 0
    assert current["state"] == TaskState.PENDING_TRANSFER.value
    assert current["delivery_hold_reason"] == "delivery_maintenance_hold"
    assert reservation.phase == "bound"
    assert reservation.submit_attempt_count == 0
    assert conn.execute("SELECT COUNT(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    conn.close()


def test_batch_binding_and_two_independent_observations(monkeypatch,tmp_path):
    from app.services.pan115 import CloudFile
    conn,engine=_engine(tmp_path)
    client=_client()
    task=_ready_task(engine,"batch","https://115.com/s/batch")
    _install_provider(monkeypatch,engine,client,_context())
    client.walk_share=AsyncMock(return_value={"files":[{"fileId":"file","name":"测试电影.mkv","size":101}]})
    client.list_bound_directory=AsyncMock(return_value=[])
    client.share_receive_status=AsyncMock(return_value={"found":True,"state":"pending","providerReceiveId":"receive-a"})
    client.offload.return_value["share_code"]="batch"
    asyncio.run(engine._submit_transfer(task))
    transfer_id=engine.store.get_task(task["id"])["transfer_job_id"]
    binding=conn.execute("SELECT * FROM transfer_target_binding WHERE transfer_id=?",(transfer_id,)).fetchone()
    assert binding["path"]==f"/incoming/自动获取/Test {{tmdb-901}}/{transfer_id}"
    assert client.offload.await_args.args[1]==binding["path"]
    from app.job_center.media_projection import MediaJobProjection
    summary = MediaJobProjection(conn,engine.store).detail(task["id"])
    assert summary["receiveDirectory"] == binding["path"] != summary["targetDir"]
    client.list_bound_directory.return_value=[CloudFile("f","测试电影.mkv",binding["path"]+"/测试电影.mkv",101,False,pickcode="pc",parent_id="incoming")]
    for state in ("pending","completed","completed"):
        client.share_receive_status.return_value["state"]=state
        engine.store.update_transfer(transfer_id,last_checked_at="2020-01-01T00:00:00+00:00")
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
        if state=="pending":
            assert client.list_bound_directory.await_count==1
        if client.list_bound_directory.await_count<3:
            assert engine.store.get_transfer(transfer_id)["state"]=="transferring"
    assert engine.store.get_transfer(transfer_id)["state"]=="completed"
    assert conn.execute("SELECT fid FROM cloud_file").fetchone()[0]=="f"
    assert client.offload.await_count==1
    conn.close()
def test_new_due_from_batch_status_persisted(monkeypatch,tmp_path):
    from datetime import datetime, timedelta, timezone
    conn,engine=_engine(tmp_path)
    client=_client()
    task=_ready_task(engine,"batch-review","https://115.com/s/batch-review")
    _install_provider(monkeypatch,engine,client,_context())
    client.walk_share=AsyncMock(return_value={"files":[{"fileId":"file","name":"测试电影.mkv","size":101}]})
    client.list_bound_directory=AsyncMock(return_value=[])
    due=(datetime.now(timezone.utc)+timedelta(minutes=20)).isoformat()
    client.share_receive_status=AsyncMock(return_value={"found":True,"state":"pending","providerReceiveId":"receive-a","providerNextCheckAt":due})
    client.offload.return_value["share_code"]="batch-review"
    asyncio.run(engine._submit_transfer(task))
    transfer_id=engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(transfer_id, last_checked_at=(datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat())
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    transfer=engine.store.get_transfer(transfer_id)
    next_run=engine.store.get_task(task["id"])["next_run_at"]
    client.share_receive_status.assert_awaited_once()
    assert transfer["provider_next_check_at"] == due
    assert next_run >= due
    assert client.offload.await_count == 1
    reads = client.share_receive_status.await_count
    listings = client.list_bound_directory.await_count
    # A repeated worker invocation before the deadline cannot query provider history.
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert client.share_receive_status.await_count == reads
    assert client.list_bound_directory.await_count == listings
    from app.application import acquisition
    from app.services import pipeline_transfer
    boundary = datetime.fromisoformat(due)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary if tz else boundary.replace(tzinfo=None)

    monkeypatch.setattr(acquisition, "datetime", Clock)
    monkeypatch.setattr(pipeline_transfer, "utcnow", lambda: boundary)
    client.share_receive_status.return_value = {"found": True, "state": "pending", "providerReceiveId": "receive-a"}
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert client.share_receive_status.await_count == reads + 1
    assert client.offload.await_count == 1
    conn.close()


def test_late_deadline_merges_only_into_same_immutable_submission(tmp_path):
    from datetime import datetime, timedelta, timezone
    from app.application import acquisition
    from app.repositories import write_transaction
    conn, engine = _engine(tmp_path)
    task = _ready_task(engine, "deadline-cas", "https://115.com/s/deadline-cas")
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/deadline-cas", "drive-a", "/incoming")
    key = transfer["id"]
    lower = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    higher = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    evidence = {"receipt": "unchanged"}
    revised = engine.store.update_transfer(key, provider_next_check_at=higher, submit_result=evidence)
    with write_transaction(conn):
        assert acquisition.preserve_provider_deadline(conn, transfer, lower)
    assert engine.store.get_transfer(key)["provider_next_check_at"] == higher
    assert engine.store.get_transfer(key)["submit_result"] == evidence
    with conn:
        conn.execute("UPDATE transfer_job SET submitted_at=?,updated_at=? WHERE id=?", (iso(),iso(),key))
    with write_transaction(conn):
        assert not acquisition.preserve_provider_deadline(conn, revised, lower)
    assert engine.store.get_transfer(key)["provider_next_check_at"] == higher
    conn.close()

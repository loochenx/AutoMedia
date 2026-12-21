"""Real SQLite transactions, ownership and concurrent player requests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.application.subscription_commands import SubscriptionCommands, SubscriptionConflict
from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.delivery_reservation import ReservationRequest
from app.contracts.moviepilot import parse_moviepilot_subscription
from app.contracts.subscriptions import SubscriptionCommand
from app.db import CloudDriveRepo, Database, SubscriptionRepo
from app.domain import resource_share_hash
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "commands.sqlite"
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(conn)
    conn.commit()
    yield conn, path
    conn.close()


def player(tmdb_id=969681, season=None):
    body = {"media_source": "themoviedb", "media_id": str(tmdb_id), "tmdbid": str(tmdb_id),
            "name": "测试作品", "year": "2026", "type": "电影" if season is None else "电视剧"}
    if season is not None:
        body["season"] = str(season)
    return parse_moviepilot_subscription(body)


def counts(conn):
    return [conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in
            ["subscription", "subscription_source", "player_subscription_id", "job_run", "job_event"]]


def test_new_native_command_is_durable_and_classification_is_queued(database, monkeypatch):
    conn, _ = database
    def classify_only_in_worker(*_args):
        raise AssertionError("classification must not run in the request transaction")
    monkeypatch.setattr("app.resource_catalog.ResourceCatalog.classify_for_subscription", classify_only_in_worker)
    result = SubscriptionCommands(conn).create(SubscriptionCommand(title="事务电影", tmdb_id=901, kind="movie"))
    assert not conn.in_transaction and counts(conn) == [1, 1, 1, 1, 1]
    job = JobStore(conn).get(result.job_id)
    assert job["target_id"] == result.subscription["id"]
    assert '"classifyResources": true' in job["metadata_json"]


def test_queue_failure_rolls_back_subscription_source_and_event(database, monkeypatch):
    conn, _ = database
    def fail(*args, **kwargs):
        raise RuntimeError("fixture queue failure")
    monkeypatch.setattr(JobStore, "_event_locked", fail)
    with pytest.raises(RuntimeError, match="fixture queue failure"):
        SubscriptionCommands(conn).create(SubscriptionCommand(title="不能半成功", tmdb_id=902, kind="movie"))
    assert counts(conn) == [0, 0, 0, 0, 0]
    assert not conn.in_transaction


def test_id_mapping_failure_rolls_back_every_part_of_player_command(database):
    conn, _ = database
    conn.execute("""CREATE TRIGGER reject_mapping BEFORE INSERT ON player_subscription_id
                    BEGIN SELECT RAISE(ABORT,'mapping rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="mapping rejected"):
        SubscriptionCommands(conn).add_player(player())
    assert counts(conn) == [0, 0, 0, 0, 0]


def test_retry_and_cancel_readd_keep_stable_integer_id_and_one_live_subscription(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    first = commands.add_player(player())
    assert first == commands.add_player(player())
    assert counts(conn) == [1, 1, 1, 1, 1]
    commands.remove_player(969681, None)
    assert commands.player_items() == []
    assert commands.add_player(player()) == first
    assert len(SubscriptionRepo(conn).fetch_all()) == 1
    commands.remove_player(969681, None)
    commands.remove_player(969681, None)
    assert commands.player_items() == []


def test_concurrent_retries_use_separate_connections_and_one_identity(database):
    conn, path = database
    def add(_):
        worker = sqlite3.connect(path, timeout=5)
        worker.row_factory = sqlite3.Row
        worker.execute("PRAGMA foreign_keys=ON")
        try:
            return SubscriptionCommands(worker).add_player(player())
        finally:
            worker.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        identifiers = list(pool.map(add, range(2)))
    assert identifiers[0] == identifiers[1]
    assert counts(conn) == [1, 1, 1, 1, 1]


def test_player_cancel_stops_native_subscription_and_queue_without_deleting_history(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    original = commands.create(player().command)
    commands.add_player(player())
    commands.remove_player(969681, None)
    saved = SubscriptionRepo(conn).fetch_all(True)[0]
    assert saved["id"] == original.subscription["id"] and not saved["enabled"]
    assert saved["archived_at"] and saved["player_cancelled_at"]
    assert commands.player_items() == []
    assert counts(conn)[3] == 1
    assert JobStore(conn).get(original.job_id)["state"] == "cancelled"
    assert conn.execute('SELECT COUNT(*) FROM subscription_source WHERE active=1').fetchone()[0] == 0


@pytest.mark.parametrize("archived", [False, True])
def test_player_does_not_override_management_pause_or_archive(database, archived):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    original = commands.create(player().command)
    if archived:
        commands.archive(original.subscription["id"])
    else:
        with conn:
            conn.execute("UPDATE subscription SET enabled=0")
    with pytest.raises(SubscriptionConflict, match="管理端"):
        commands.add_player(player())
    assert counts(conn)[2] == 1


def test_admin_archive_of_player_only_subscription_cannot_be_undone_by_player(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player())
    commands.archive(commands.player_items()[0]["id"])
    with pytest.raises(SubscriptionConflict, match="管理端"):
        commands.add_player(player())


def test_specials_and_first_season_remain_distinct_and_remove_is_precise(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    special = commands.add_player(player(213375, 0))
    regular = commands.add_player(player(213375, 1))
    assert special != regular
    with pytest.raises(SubscriptionConflict, match="指定季号"):
        commands.remove_player(213375, None)
    commands.remove_player(213375, 1)
    assert [item["season"] for item in commands.player_items()] == [0]


def test_whole_show_subscription_blocks_overlapping_player_season(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.create(SubscriptionCommand(title="整剧", tmdb_id=213375, kind="tv"))
    with pytest.raises(SubscriptionConflict, match="整剧"):
        commands.add_player(player(213375, 1))
    assert counts(conn)[0] == 1


def test_cancel_unstarted_task_is_audited_and_readd_does_not_resurrect_it(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player())
    task, _ = PipelineStore(conn).create_task(commands.player_items()[0], 0, 0)
    commands.remove_player(969681, None)
    assert PipelineStore(conn).get_task(task["id"])["state"] == "cancelled"


def test_rex_cancels_proven_no_effect_transfer_failure_and_keeps_history(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player())
    subscription = commands.player_items()[0]
    store = PipelineStore(conn)
    task, _ = store.create_task(subscription, 0, 0)
    transfer_url = "https://115cdn.com/s/rex-safe-rejection"
    source = resource_share_hash(transfer_url)
    now = datetime.now(timezone.utc)
    with conn:
        conn.execute(
            """INSERT INTO asset_root
               (id,path,marker_sha256,device,inode,binding_version,health,
                registered_at,updated_at)
               VALUES ('rex-root','/media',?,1,2,1,'healthy',?,?)""",
            ("a" * 64, now.isoformat(), now.isoformat()),
        )
        conn.execute(
            """UPDATE pipeline_task
               SET state='pending_transfer',completion_policy='asset_delivery_v1'
               WHERE id=?""",
            (task["id"],),
        )
    service = DeliveryReservationService(conn)
    reserved = service.reserve(ReservationRequest(
        task_id=task["id"], root_id="rex-root", binding_version=1,
        drive_id="drive-a", media_kind="movie", tmdb_id=969681,
        season=None, episode=None, source_sha256=source,
    ))
    CloudDriveRepo(conn).add({"id": "drive-a", "name": "115 fixture", "kind": "pan115"})
    transfer = store.find_or_create_transfer(
        task["id"], transfer_url,
        "drive-a", "/incoming",
    )
    service.bind_transfer(reserved.reservation.id, task["id"], transfer["id"])
    service.authorize_submit(
        reserved.reservation.id, task["id"], "worker-rex",
        lease_until=now + timedelta(minutes=5), now=now,
    )
    with conn:
        conn.execute(
            """UPDATE transfer_job SET state='failed',receive_phase='failed',
                   failure_code='share_receive_rejected',provider_code='4200045'
               WHERE id=?""",
            (transfer["id"],),
        )
        conn.execute(
            """UPDATE pipeline_task SET state='failed',failure_stage='transfer',
                   failure_code='share_receive_rejected',retryable=1,lease_until=NULL
               WHERE id=?""",
            (task["id"],),
        )
    service.record_outcome(
        reserved.reservation.id, transfer["id"], str(uuid4()), "failed",
    )

    commands.remove_player(969681, None)

    assert store.get_task(task["id"])["state"] == "cancelled"
    assert conn.execute(
        "SELECT state FROM transfer_job WHERE id=?", (transfer["id"],),
    ).fetchone()[0] == "failed"
    assert conn.execute(
        "SELECT COUNT(*) FROM delivery_transfer_submit_guard WHERE transfer_job_id=?",
        (transfer["id"],),
    ).fetchone()[0] == 1
    saved = SubscriptionRepo(conn).fetch_all(True)[0]
    assert not saved["enabled"] and saved["archived_at"]
    assert PipelineStore(conn).events(task["id"])[-1]["to_state"] == "cancelled"
    commands.add_player(player())
    assert PipelineStore(conn).get_task(task["id"])["state"] == "cancelled"


@pytest.mark.parametrize("state", ["searching", "transferring", "pending_organize", "awaiting_delivery"])
def test_unsafe_cancel_preserves_source_subscription_and_task(database, state):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player())
    task, _ = PipelineStore(conn).create_task(commands.player_items()[0], 0, 0)
    with conn:
        conn.execute("UPDATE pipeline_task SET state=? WHERE id=?", (state, task["id"]))
    with pytest.raises(SubscriptionConflict, match="稍后取消"):
        commands.remove_player(969681, None)
    assert len(commands.player_items()) == 1
    assert SubscriptionRepo(conn).fetch_all()[0]["enabled"]
    assert PipelineStore(conn).get_task(task["id"])["state"] == state


def test_running_reconcile_cannot_race_with_last_owner_removal(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player())
    with conn:
        conn.execute("UPDATE job_run SET state='running'")
    with pytest.raises(SubscriptionConflict):
        commands.remove_player(969681, None)
    assert len(commands.player_items()) == 1


def test_native_update_keeps_player_id_and_null_semantics(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    identifier = commands.add_player(player(213375, 1))
    subscription_id = commands.player_items()[0]["id"]
    commands.update_native(subscription_id, {"enabled": False, "category": "自选", "aliases": None})
    assert commands.player_items() == []  # Management pause is respected by the player.
    assert conn.execute("SELECT id FROM player_subscription_id WHERE subscription_id=?", (subscription_id,)).fetchone()[0] == identifier
    saved = SubscriptionRepo(conn).fetch_all(True)[0]
    assert saved["category"] == "自选" and not saved["enabled"]
    assert conn.execute("SELECT active FROM subscription_source WHERE source='native'").fetchone()[0] == 1
    commands.archive(subscription_id)
    with pytest.raises(SubscriptionConflict, match="恢复"):
        commands.update_native(subscription_id, {"enabled": True})


def test_native_update_failure_rolls_back_fields_and_source(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    first = commands.create(SubscriptionCommand(title="剧集", tmdb_id=300, kind="tv", season=1))
    second = commands.create(SubscriptionCommand(title="剧集", tmdb_id=300, kind="tv", season=2))
    with pytest.raises(SubscriptionConflict):
        commands.update_native(second.subscription["id"], {"category": "不应保存", "season": 1})
    saved = next(item for item in SubscriptionRepo(conn).fetch_all(True) if item["id"] == second.subscription["id"])
    assert saved["season"] == 2 and saved["category"] == "剧集"
    assert first.subscription["id"] != second.subscription["id"]


def test_selection_preferences_can_be_reset_without_work_or_ownership_change(database):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.subscriptions import create_router

    conn, _ = database
    commands = SubscriptionCommands(conn)
    commands.add_player(player(211199, 1))
    subscription_id = commands.player_items()[0]["id"]
    before = counts(conn)
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(subscription_application=lambda: commands)))
    with TestClient(app) as client:
        url = f"/subscriptions/{subscription_id}"
        assert client.put(url, json={"resolution": "4K", "quality": "HDR,HEVC", "preferredSource": "rss"}).status_code == 200
        sub = SubscriptionRepo(conn).get(subscription_id)
        assert [sub[field] for field in ("resolution", "quality", "preferred_source")] == ["4K", "HDR,HEVC", "rss"]
        assert client.put(url, json={"quality": None}).status_code == 200
        sub = SubscriptionRepo(conn).get(subscription_id)
        assert [sub[field] for field in ("resolution", "quality", "preferred_source")] == ["4K", None, "rss"]
        assert client.put(url, json={"resolution": None, "preferredSource": None}).status_code == 200
        sub = SubscriptionRepo(conn).get(subscription_id)
        assert [sub[field] for field in ("resolution", "quality", "preferred_source")] == [None, None, None]
        assert client.put(url, json={"preferredSource": "unknown"}).status_code == 422
    assert counts(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0


def test_edit_or_restore_must_not_overlap_whole_series(database):
    conn, _ = database
    commands = SubscriptionCommands(conn)
    for season in (1, 2):
        commands.create(SubscriptionCommand(title="分季", tmdb_id=12345, kind="tv", season=season), create_only=True)
    first, second = [row[0] for row in conn.execute("SELECT id FROM subscription ORDER BY season")]
    with pytest.raises(SubscriptionConflict, match="重叠"):
        commands.update_native(first, {"wholeSeries": True})
    commands.archive(second)
    commands.update_native(first, {"wholeSeries": True})
    with pytest.raises(SubscriptionConflict, match="重叠"):
        commands.restore(second)
    assert conn.execute("SELECT count(*) FROM subscription WHERE archived_at IS NULL").fetchone()[0] == 1

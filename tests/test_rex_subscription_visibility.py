"""Rex sees native subscriptions and cancels the same durable subscription."""

import sqlite3

import pytest

from app.application.subscription_commands import SubscriptionCommands, SubscriptionConflict, player_item
from app.contracts.moviepilot import parse_moviepilot_subscription
from app.contracts.subscriptions import SubscriptionCommand
from app.db import Database, SubscriptionRepo
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore


@pytest.fixture
def conn(tmp_path):
    connection = sqlite3.connect(tmp_path / "rex.sqlite")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(connection)
    yield connection
    connection.close()


def native(conn, tmdb_id=1201, kind="movie", season=None, **preferences):
    return SubscriptionCommands(conn).create(SubscriptionCommand(
        title="管理端作品", tmdb_id=tmdb_id, kind=kind, season=season, **preferences,
    ))


def player_request(tmdb_id=1201, season=None):
    body = {"media_source": "themoviedb", "media_id": str(tmdb_id), "name": "播放器名称",
            "type": "电影" if season is None else "电视剧", "year": "2026"}
    if season is not None:
        body["season"] = season
    return parse_moviepilot_subscription(body)


def test_all_enabled_native_subscriptions_are_visible_with_stable_ids_and_metadata(conn):
    commands = SubscriptionCommands(conn)
    movie = native(conn, poster_path="/poster.jpg", release_date="2024-03-02")
    special = native(conn, 1202, "tv", 0, first_air_date="2025-01-01", start_episode=3)
    paused = native(conn, 1203)
    archived = native(conn, 1204)
    commands.archive(archived.subscription["id"])
    with conn:
        conn.execute("UPDATE subscription SET enabled=0 WHERE id=?", (paused.subscription["id"],))
    changes = conn.total_changes
    items = commands.player_items()
    assert {item["id"] for item in items} == {movie.subscription["id"], special.subscription["id"]}
    assert all(type(item["player_id"]) is int for item in items)
    assert items == SubscriptionCommands(conn).player_items()
    assert conn.total_changes == changes  # Reads never create sources or jobs.
    movie_view = player_item(commands.player_lookup(1201, None))
    assert movie_view["name"] == "管理端作品" and movie_view["year"] == "2024"
    assert movie_view["poster"] == "https://image.tmdb.org/t/p/w342/poster.jpg"
    special_view = player_item(commands.player_lookup(1202, 0))
    assert special_view["season"] == 0 and special_view["start_episode"] == 3
    assert special_view["year"] == "2025"
    assert conn.execute("SELECT COUNT(*) FROM subscription_source WHERE source LIKE 'player:%'").fetchone()[0] == 0


def test_cancel_native_then_readd_preserves_id_preferences_and_history(conn):
    commands = SubscriptionCommands(conn)
    original = native(conn, 1202, "tv", 0, category="纪录片", resolution="4K", quality="HDR", start_episode=3)
    external_id = commands.player_items()[0]["player_id"]
    from current_pipeline import configured_store
    task, _ = configured_store(conn).create_task(original.subscription, 0, 3)
    commands.remove_player(1202, 0)
    saved = SubscriptionRepo(conn).fetch_all(True)[0]
    assert not saved["enabled"] and saved["archived_at"] and saved["player_cancelled_at"]
    assert commands.player_items() == []
    assert PipelineStore(conn).get_task(task["id"])["state"] == "cancelled"
    assert PipelineStore(conn).events(task["id"])[-1]["to_state"] == "cancelled"
    assert JobStore(conn).get(original.job_id)["state"] == "cancelled"
    assert conn.execute("SELECT COUNT(*) FROM job_event WHERE job_id=?", (original.job_id,)).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM subscription_source WHERE active=1").fetchone()[0] == 0
    assert commands.add_player(player_request(1202, 0)) == external_id
    restored = SubscriptionRepo(conn).fetch_all()[0]
    for key in ("id", "title", "category", "resolution", "quality", "start_episode"):
        assert restored[key] == original.subscription[key]
    assert restored["player_cancelled_at"] is None
    assert PipelineStore(conn).get_task(task["id"])["state"] == "cancelled"
    assert conn.execute("SELECT COUNT(*) FROM job_run WHERE state='queued'").fetchone()[0] == 1


def test_admin_archive_after_rex_cancel_still_prevents_rex_restoration(conn):
    commands = SubscriptionCommands(conn)
    original = native(conn)
    commands.remove_player(1201, None)
    commands.archive(original.subscription["id"])
    with pytest.raises(SubscriptionConflict, match="管理端"):
        commands.add_player(player_request())
    assert not SubscriptionRepo(conn).fetch_all(True)[0]["enabled"]


def test_whole_show_is_visible_and_cancelled_only_as_a_whole(conn):
    commands = SubscriptionCommands(conn)
    original = native(conn, 1202, "tv")
    assert player_item(commands.player_lookup(1202, None))["season"] is None
    with pytest.raises(SubscriptionConflict, match="整剧"):
        commands.remove_player(1202, 1)
    assert commands.player_items()[0]["id"] == original.subscription["id"]
    commands.remove_player(1202, None)
    assert commands.player_items() == []


def test_same_tmdb_movie_and_tv_cannot_be_cancelled_by_ambiguous_request(conn):
    commands = SubscriptionCommands(conn)
    movie = native(conn)
    native(conn, kind="tv", season=0)
    with pytest.raises(SubscriptionConflict, match="范围不明确"):
        commands.player_lookup(1201, None)
    with pytest.raises(SubscriptionConflict, match="指定季号"):
        commands.remove_player(1201, None)
    assert len(commands.player_items()) == 2
    commands.remove_player(1201, 0)
    assert [item["id"] for item in commands.player_items()] == [movie.subscription["id"]]
    commands.remove_player(1201, None)
    assert commands.player_items() == []


@pytest.mark.parametrize("state", ["queued", "waiting_retry", "waiting_user"])
def test_cancel_removes_unstarted_job_from_worker_queue(conn, state):
    commands = SubscriptionCommands(conn)
    original = native(conn)
    with conn:
        conn.execute("UPDATE job_run SET state=? WHERE id=?", (state, original.job_id))
    commands.remove_player(1201, None)
    assert JobStore(conn).acquire() is None
    job = JobStore(conn).get(original.job_id)
    assert job["state"] == "cancelled" and job["cancel_requested"]
    assert job["completed_at"] and job["next_run_at"] is None


@pytest.mark.parametrize("state,facts", [
    ("transferring", {}), ("pending_organize", {}),
    ("pending_search", {"lease_until": "2999-01-01T00:00:00+00:00"}),
    ("failed", {"delivery_hold_reason": "needs_review"}),
    ("failed", {"transfer_job_id": "already-started"}),
    ("failed", {"drivemby_gate_json": '{"status":"applied"}'}),
])
def test_native_cancel_during_work_is_atomic_and_preserves_every_record(conn, state, facts):
    commands = SubscriptionCommands(conn)
    original = native(conn)
    task, _ = PipelineStore(conn).create_task(original.subscription, 0, 0)
    with conn:
        for key, value in {"state": state, **facts}.items():
            conn.execute(f"UPDATE pipeline_task SET {key}=? WHERE id=?", (value, task["id"]))
    changes = conn.total_changes
    with pytest.raises(SubscriptionConflict, match="稍后取消"):
        commands.remove_player(1201, None)
    assert conn.total_changes == changes
    assert commands.player_items()[0]["id"] == original.subscription["id"]
    assert JobStore(conn).get(original.job_id)["state"] == "queued"
    assert PipelineStore(conn).get_task(task["id"])["state"] == state


def test_queue_audit_failure_rolls_back_cancellation(conn, monkeypatch):
    commands = SubscriptionCommands(conn)
    original = native(conn)
    task, _ = PipelineStore(conn).create_task(original.subscription, 0, 0)
    def fail(*_args, **_kwargs):
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(JobStore, "_event_locked", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        commands.remove_player(1201, None)
    assert SubscriptionRepo(conn).fetch_all()[0]["enabled"]
    assert JobStore(conn).get(original.job_id)["state"] == "queued"
    assert PipelineStore(conn).get_task(task["id"])["state"] == "pending_search"
    assert conn.execute("SELECT active FROM subscription_source").fetchone()[0] == 1


def test_v84_upgrade_backfills_native_ids_and_preserves_existing_ids_and_permissions(tmp_path, monkeypatch):
    from app import migrations

    discovered = migrations.discover()
    connection = sqlite3.connect(tmp_path / "upgrade.sqlite")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(migrations, "discover", lambda: [item for item in discovered if item[0] <= 84])
            Database.run_migrations(connection)
        with connection:
            for tmdb_id, (identifier, enabled, archived) in enumerate([
                ("native", 1, None), ("paused", 0, None),
                ("archived", 0, "2026-10-01"), ("rex", 1, None),
            ], start=100):
                connection.execute("""INSERT INTO subscription(id,title,tmdb_id,kind,enabled,archived_at,created_at)
                    VALUES(?,?,?,'movie',?,?,'2026-10-01')""",
                    (identifier, identifier, tmdb_id, enabled, archived))
            connection.execute("INSERT INTO player_subscription_id VALUES(27,'rex','2026','2026-10-01')")
        Database.run_migrations(connection)
        ids = {row["subscription_id"]: row["id"] for row in connection.execute("SELECT * FROM player_subscription_id")}
        assert len(ids) == 4 and ids["rex"] == 27 and ids["native"] > 27
        assert {row["id"] for row in SubscriptionCommands(connection).player_items()} == {"native", "rex"}
        assert connection.execute("SELECT allow_remove FROM player_subscription_settings").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM subscription_source").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0
        Database.run_migrations(connection)
        assert {row["subscription_id"]: row["id"] for row in connection.execute("SELECT * FROM player_subscription_id")} == ids
    finally:
        connection.close()

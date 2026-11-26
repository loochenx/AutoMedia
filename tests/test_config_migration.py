import json
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

import pytest

import app.migrations as migrations_pkg
from app.config import (
    CLOUD_PATH_PICKER_RESET_VERSION,
    AppConfig,
    AppPaths,
    CredentialStore,
)
from app.db import Database
from app.pipeline_store import iso
from app.migrations.v25_transfer_confirmation import apply as apply_v25
from app.migrations.v40_transfer_phase_backfill import VERSION as VERSION_V40
from app.migrations.v40_transfer_phase_backfill import apply as apply_v40
from app.migrations.v42_clean_proxy_poster_paths import VERSION as VERSION_V42
from app.migrations.v42_clean_proxy_poster_paths import apply as apply_v42
from app.migrations.v49_auto_select_parked_tasks import VERSION as VERSION_V49
from app.migrations.v49_auto_select_parked_tasks import apply as apply_v49
from app.migrations.v53_clear_stale_failure_notes import VERSION as VERSION_V53
from app.migrations.v53_clear_stale_failure_notes import apply as apply_v53
from app.migrations.v57_task_notified import VERSION as VERSION_V57
from app.migrations.v57_task_notified import apply as apply_v57


def test_legacy_tmdb_key_is_migrated_and_files_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    monkeypatch.setattr(AppPaths, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(AppPaths, "SECRETS", tmp_path / "secrets.json")
    monkeypatch.setattr(AppPaths, "SESSION_KEY", tmp_path / "session.key")
    monkeypatch.setattr(AppPaths, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(AppPaths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(AppPaths, "STRM", tmp_path / "strm")
    monkeypatch.setattr(AppPaths, "BACKUP", tmp_path / "backups")
    AppPaths.CONFIG.write_text(json.dumps({"tmdbAPIKey": "legacy-secret", "targetDir": "/Library", "localMediaRoot": "/media"}))
    AppPaths.CONFIG.chmod(0o644)

    config = AppConfig.load()

    assert config.tmdbAPIKey == "legacy-secret"
    assert config.tempDir == ""
    assert config.targetDir == ""
    assert config.localMediaRoot == "/media"
    assert CredentialStore.get("tmdb.api_key") == "legacy-secret"
    persisted = json.loads(AppPaths.CONFIG.read_text())
    assert "tmdbAPIKey" not in persisted
    assert persisted["cloudPathPickerResetVersion"] == CLOUD_PATH_PICKER_RESET_VERSION
    assert stat.S_IMODE(AppPaths.CONFIG.stat().st_mode) == 0o600
    assert stat.S_IMODE(AppPaths.SECRETS.stat().st_mode) == 0o600


def test_cloud_paths_are_reset_once_then_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(AppPaths, "SECRETS", tmp_path / "secrets.json")
    AppPaths.CONFIG.write_text(json.dumps({
        "tempDir": "/legacy-temp",
        "targetDir": "/legacy-media",
        "localMediaRoot": "/media",
    }))

    first = AppConfig.load()
    assert first.tempDir == ""
    assert first.targetDir == ""

    first.tempDir = "/已选/临时"
    first.targetDir = "/已选/媒体"
    first.save()
    restored = AppConfig.load()
    assert restored.tempDir == "/已选/临时"
    assert restored.targetDir == "/已选/媒体"


def test_corrupt_configuration_fails_closed_instead_of_becoming_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(AppPaths, "SECRETS", tmp_path / "secrets.json")
    AppPaths.CONFIG.write_text("{broken", encoding="utf-8")
    AppPaths.SECRETS.write_text("[]", encoding="utf-8")

    with pytest.raises(RuntimeError, match="config.json"):
        AppConfig.load()
    with pytest.raises(RuntimeError, match="secrets.json"):
        CredentialStore.load()


def _transfer_job_fixture() -> sqlite3.Connection:
    """A minimal pre-v25 transfer_job table with the v25 column already added."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE schema_migration (
            version TEXT PRIMARY KEY, applied_at DATETIME NOT NULL
        );
        CREATE TABLE transfer_job (
            id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            updated_at DATETIME,
            receive_phase TEXT NOT NULL DEFAULT 'submitted'
        );
        CREATE TABLE pipeline_task (id TEXT PRIMARY KEY);
        """
    )
    conn.executemany(
        "INSERT INTO transfer_job(id, state, receive_phase) VALUES(?, ?, ?)",
        [
            ("legacy-done", "completed", "submitted"),
            ("legacy-failed", "failed", "submitted"),
            ("in-flight", "transferring", "submitted"),
            ("already-mapped", "completed", "completed"),
            ("timed-out", "failed", "timed_out"),
        ],
    )
    return conn


def test_v40_restores_terminal_phases_without_touching_live_transfers():
    conn = _transfer_job_fixture()
    apply_v40(conn)

    phases = {
        row["id"]: row["receive_phase"]
        for row in conn.execute("SELECT id, receive_phase FROM transfer_job")
    }
    assert phases["legacy-done"] == "completed"
    assert phases["legacy-failed"] == "failed"
    # An in-flight transfer keeps its phase; the repair must not wake any task.
    assert phases["in-flight"] == "submitted"
    # Rows the engine already wrote correctly are left exactly as they are.
    assert phases["already-mapped"] == "completed"
    assert phases["timed-out"] == "timed_out"
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migration WHERE version = ?", (VERSION_V40,)
    ).fetchone()[0] == 1
    conn.close()


def test_v25_backfill_matches_the_value_add_column_actually_writes():
    conn = _transfer_job_fixture()
    conn.execute("DELETE FROM transfer_job WHERE id != 'legacy-done'")
    apply_v25(conn)

    # ADD COLUMN ... NOT NULL DEFAULT 'submitted' fills every existing row, so
    # a NULL/'' guard would silently skip the whole backfill.
    assert conn.execute(
        "SELECT receive_phase FROM transfer_job WHERE id = 'legacy-done'"
    ).fetchone()[0] == "completed"
    conn.close()


def test_every_migration_module_is_discovered_and_ordered():
    from app.migrations import discover

    found = discover()
    numbers = [number for number, _, _ in found]

    # Discovery replaces a hand-maintained dispatch list. A file that lands in
    # the package without being reachable used to fail silently.
    files = sorted(
        path.stem for path in Path(migrations_pkg.__path__[0]).glob("v*.py")
    )
    assert sorted(version for _, version, _ in found) == files
    assert numbers == sorted(numbers)
    assert len(set(numbers)) == len(numbers), "存在重复的迁移编号"
    for _, version, module in found:
        # A copied migration that keeps the original VERSION would re-record an
        # already-applied version and skip its own work.
        assert module.VERSION == version
        assert callable(module.apply)


def test_all_discovered_migrations_are_recorded_after_initialize(tmp_path, monkeypatch):
    from app.migrations import discover

    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    monkeypatch.setattr(AppPaths, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(AppPaths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(AppPaths, "STRM", tmp_path / "strm")
    monkeypatch.setattr(AppPaths, "BACKUP", tmp_path / "backups")
    Database.close_connection()
    Database.initialize()

    conn = Database.connect()
    recorded = {row[0] for row in conn.execute("SELECT version FROM schema_migration")}
    conn.close()

    # Catches a migration that runs but forgets to insert its own version,
    # which would make it re-run on every start.
    missing = {version for _, version, _ in discover()} - recorded
    assert not missing, f"迁移未写入 schema_migration: {sorted(missing)}"


def test_v42_clears_poster_paths_that_point_back_at_our_own_proxy():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute("DELETE FROM schema_migration WHERE version = ?", (VERSION_V42,))
    conn.executemany(
        """INSERT INTO subscription(
               id, tmdb_id, kind, title, poster_path, created_at
           ) VALUES(?, ?, 'tv', ?, ?, '2026-08-20T00:00:00+00:00')""",
        [
            ("proxy", 1, "回环海报", "/api/v1/library/poster/FnEmby/14943"),
            ("tmdb", 2, "正常海报", "/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"),
            ("blank", 3, "本来就没有", None),
        ],
    )
    apply_v42(conn)

    posters = {
        row["id"]: row["poster_path"]
        for row in conn.execute("SELECT id, poster_path FROM subscription")
    }
    assert posters == {
        "proxy": None, "tmdb": "/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg", "blank": None,
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migration WHERE version = ?", (VERSION_V42,)
    ).fetchone()[0] == 1
    conn.close()


def test_v49_only_reruns_selection_for_tasks_that_never_chose_a_source():
    """选源改成自动取第一名之后，之前停在待人工选源的那批要能自己动起来。

    状态机没有从待人工选源退回待检索的边，所以已经停在那儿的任务享受不到新规
    则。这里退回的只能是「从没选过、也没试过转存」的那些——带着尝试次数或已选
    候选的是转存失败退回来的，自动重选大概率原地撞上同一个失败。
    """

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute("DELETE FROM schema_migration WHERE version = ?", (VERSION_V49,))
    conn.execute(
        """INSERT INTO subscription(id, tmdb_id, kind, title, created_at)
           VALUES('sub', 259537, 'tv', '仙逆', '2026-08-20T00:00:00+00:00')"""
    )
    conn.executemany(
        """INSERT INTO pipeline_task(
               id, subscription_id, tmdb_id, media_kind, title, season, episode,
               state, attempt_count, selected_candidate_id, forced_candidate_id,
               created_at, updated_at
           ) VALUES(?, 'sub', 259537, 'tv', '仙逆', 1, ?, ?, ?, ?, ?,
                    '2026-08-20T00:00:00+00:00', '2026-08-20T00:00:00+00:00')""",
        [
            ("never-chose", 151, "awaiting_selection", 0, None, None),
            ("transfer-failed", 152, "awaiting_selection", 2, None, None),
            ("已选过", 153, "awaiting_selection", 0, "cand-a", None),
            ("人工指定", 154, "awaiting_selection", 0, None, "cand-b"),
            ("等资源", 155, "waiting_resource", 0, None, None),
        ],
    )
    apply_v49(conn)

    states = {
        row["id"]: row["state"]
        for row in conn.execute("SELECT id, state FROM pipeline_task")
    }
    assert states == {
        "never-chose": "pending_search",
        "transfer-failed": "awaiting_selection",
        "已选过": "awaiting_selection",
        "人工指定": "awaiting_selection",
        "等资源": "waiting_resource",
    }
    # 退回去的那条要能被 worker 立刻捡起来，并且在时间线上交代自己为什么动了。
    woken = conn.execute(
        "SELECT next_run_at, lease_until FROM pipeline_task WHERE id = 'never-chose'"
    ).fetchone()
    assert woken["lease_until"] is None
    # acquire_next 拿 iso() 跟 next_run_at 做字符串比较。写成不带时区的本地时间
    # 在 UTC+8 的容器里会大出八小时，任务退回去了却一天都轮不到它。
    assert datetime.fromisoformat(woken["next_run_at"]).tzinfo is not None
    assert woken["next_run_at"] <= iso()
    events = conn.execute(
        "SELECT task_id, from_state, to_state FROM pipeline_event"
    ).fetchall()
    assert [(row["task_id"], row["from_state"], row["to_state"]) for row in events] == [
        ("never-chose", "awaiting_selection", "pending_search"),
    ]
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migration WHERE version = ?", (VERSION_V49,)
    ).fetchone()[0] == 1
    conn.close()


def test_v53_takes_the_old_failure_note_off_tasks_that_moved_on():
    """一集已经入库了，卡片上不该还挂着当初转存被拒的那句话。

    ``transition`` 以前不碰失败三件套，于是状态与说明各说各的，还多一个按下去
    只会报错的「重试」。真正 failed 的那些一列都不能动——它们的失败信息正是现
    在要看的东西。
    """

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute("DELETE FROM schema_migration WHERE version = ?", (VERSION_V53,))
    conn.execute(
        """INSERT INTO subscription(id, tmdb_id, kind, title, created_at)
           VALUES('sub', 271016, 'tv', '遮天', '2026-08-20T00:00:00+00:00')"""
    )
    conn.executemany(
        """INSERT INTO pipeline_task(
               id, subscription_id, tmdb_id, media_kind, title, season, episode,
               state, failure_stage, failure_code, failure_detail, retryable,
               created_at, updated_at
           ) VALUES(?, 'sub', 271016, 'tv', '遮天', 1, ?, ?, ?, ?, ?, ?,
                    '2026-08-20T00:00:00+00:00', '2026-08-20T00:00:00+00:00')""",
        [
            ("入库了", 177, "completed", "transfer",
             "share_unavailable_uncertain", "115 未明确确认分享内容", 1),
            ("等 Emby", 175, "awaiting_delivery", "transfer",
             "share_unavailable_uncertain", "115 未明确确认分享内容", 1),
            ("真失败", 178, "failed", "transfer",
             "share_unavailable_uncertain", "115 未明确确认分享内容", 1),
            ("干净的", 179, "waiting_resource", None, None, None, 0),
        ],
    )
    apply_v53(conn)

    notes = {
        row["id"]: (row["failure_stage"], row["failure_code"],
                    row["failure_detail"], row["retryable"])
        for row in conn.execute(
            """SELECT id, failure_stage, failure_code, failure_detail, retryable
               FROM pipeline_task"""
        )
    }
    assert notes["入库了"] == (None, None, None, 0)
    assert notes["等 Emby"] == (None, None, None, 0)
    assert notes["干净的"] == (None, None, None, 0)
    assert notes["真失败"] == (
        "transfer", "share_unavailable_uncertain", "115 未明确确认分享内容", 1,
    )
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migration WHERE version = ?", (VERSION_V53,)
    ).fetchone()[0] == 1
    conn.close()


def test_v57_does_not_announce_the_whole_history_on_upgrade():
    """升级之后第一件事，不能是把几个月的入库记录当新消息推一遍。

    通知从「一集一条、就地发」改成「一部一条、调度循环扫」之后，判据变成了
    ``notified_at IS NULL``。历史上那些集是真发过的，只是当时没地方记——所以
    回填 ``updated_at``，也就是它们各自入库的那一刻。还没入库的一列不填：它们
    将来入库时本来就该被播报。
    """

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute("DELETE FROM schema_migration WHERE version = ?", (VERSION_V57,))
    conn.execute("UPDATE pipeline_task SET notified_at = NULL")
    conn.execute(
        """INSERT INTO subscription(id, tmdb_id, kind, title, created_at)
           VALUES('sub', 271016, 'tv', '遮天', '2026-08-20T00:00:00+00:00')"""
    )
    conn.executemany(
        """INSERT INTO pipeline_task(
               id, subscription_id, tmdb_id, media_kind, title, season, episode,
               state, retryable, created_at, updated_at
           ) VALUES(?, 'sub', 271016, 'tv', '遮天', 1, ?, ?, 0,
                    '2026-08-20T00:00:00+00:00', ?)""",
        [
            ("老的", 175, "completed", "2026-08-21T03:00:00+00:00"),
            ("也老的", 177, "completed", "2026-08-21T03:00:30+00:00"),
            ("还没入库", 179, "waiting_resource", "2026-08-21T03:01:00+00:00"),
        ],
    )
    apply_v57(conn)

    marks = {
        row["id"]: row["notified_at"]
        for row in conn.execute("SELECT id, notified_at FROM pipeline_task")
    }
    assert marks == {
        "老的": "2026-08-21T03:00:00+00:00",
        "也老的": "2026-08-21T03:00:30+00:00",
        "还没入库": None,
    }
    conn.close()

def test_pansou_uses_deployment_bridge_only_when_address_is_unset(tmp_path):
    import os
    import subprocess
    import sys

    # Start a new process, as Compose does when it applies the environment.
    subprocess.run([sys.executable, "-c", """
import json
from app.config import AppConfig, AppPaths
assert AppConfig.load().pansouAPIAddress == "http://172.19.0.1:805"
AppPaths.CONFIG.write_text("{}")
assert AppConfig.load().pansouAPIAddress == "http://172.19.0.1:805"
for saved in ("https://search.example.com", "", None):
    AppPaths.CONFIG.write_text(json.dumps({"pansouAPIAddress": saved}))
    assert AppConfig.load().pansouAPIAddress == saved
"""], env={**os.environ, "AUTOMEDIA_DATA_DIR": str(tmp_path), "AUTOMEDIA_BRIDGE_IP": "172.19.0.1"}, check=True)


def test_legacy_sqlite_blocks_silent_empty_database_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    (tmp_path / "mediaauto.sqlite").write_bytes(b"legacy-sqlite-bytes")

    with pytest.raises(RuntimeError, match="mediaauto.sqlite"):
        Database.connect()
    assert not (tmp_path / "automedia.sqlite").exists()

    (tmp_path / "automedia.sqlite").touch()
    conn = Database.connect()
    conn.close()

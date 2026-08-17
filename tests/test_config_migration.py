import json
import sqlite3
import stat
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
from app.migrations.v25_transfer_confirmation import apply as apply_v25
from app.migrations.v40_transfer_phase_backfill import VERSION as VERSION_V40
from app.migrations.v40_transfer_phase_backfill import apply as apply_v40


def test_legacy_tmdb_key_is_migrated_and_files_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediaauto.sqlite")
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
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediaauto.sqlite")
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


def test_legacy_database_is_adopted_instead_of_starting_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediaauto.sqlite")
    monkeypatch.setattr(AppPaths, "LEGACY_DB", tmp_path / "mediavault.sqlite")
    AppPaths.LEGACY_DB.write_bytes(b"legacy-database")
    Path(f"{AppPaths.LEGACY_DB}-wal").write_bytes(b"legacy-wal")
    Path(f"{AppPaths.LEGACY_DB}-shm").write_bytes(b"legacy-shm")

    assert AppPaths.adopt_legacy_database() is True

    # The rename must carry the WAL sidecars, or committed transactions that
    # have not been checkpointed would be lost.
    assert AppPaths.DB.read_bytes() == b"legacy-database"
    assert Path(f"{AppPaths.DB}-wal").read_bytes() == b"legacy-wal"
    assert Path(f"{AppPaths.DB}-shm").read_bytes() == b"legacy-shm"
    assert not AppPaths.LEGACY_DB.exists()


def test_adoption_never_overwrites_an_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediaauto.sqlite")
    monkeypatch.setattr(AppPaths, "LEGACY_DB", tmp_path / "mediavault.sqlite")
    AppPaths.DB.write_bytes(b"current-database")
    AppPaths.LEGACY_DB.write_bytes(b"legacy-database")

    assert AppPaths.adopt_legacy_database() is False
    assert AppPaths.DB.read_bytes() == b"current-database"
    assert AppPaths.LEGACY_DB.exists()


def test_legacy_env_prefix_is_still_honoured(monkeypatch):
    from app.config import env_setting

    monkeypatch.delenv("MEDIAAUTO_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("MEDIAVAULT_ADMIN_PASSWORD", "legacy-password-value")
    # An existing .env keeps working after the rename.
    assert env_setting("ADMIN_PASSWORD") == "legacy-password-value"

    monkeypatch.setenv("MEDIAAUTO_ADMIN_PASSWORD", "current-password-value")
    assert env_setting("ADMIN_PASSWORD") == "current-password-value"
    assert env_setting("NOT_SET_ANYWHERE", "fallback") == "fallback"

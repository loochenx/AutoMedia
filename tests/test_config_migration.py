import json
import stat
import pytest

from app.config import (
    CLOUD_PATH_PICKER_RESET_VERSION,
    AppConfig,
    AppPaths,
    CredentialStore,
)


def test_legacy_tmdb_key_is_migrated_and_files_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "mediavault.sqlite")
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

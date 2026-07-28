import json
import stat

from app.config import AppConfig, AppPaths, CredentialStore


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
    assert config.targetDir == "/Library"
    assert config.localMediaRoot == "/media"
    assert CredentialStore.get("tmdb.api_key") == "legacy-secret"
    assert "tmdbAPIKey" not in json.loads(AppPaths.CONFIG.read_text())
    assert stat.S_IMODE(AppPaths.CONFIG.stat().st_mode) == 0o600
    assert stat.S_IMODE(AppPaths.SECRETS.stat().st_mode) == 0o600

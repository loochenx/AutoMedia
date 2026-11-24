"""Failure after a live settings replacement must restore both documents."""

import json
import os
import subprocess
import sys
from pathlib import Path
import stat

import pytest

import app.config as settings
from app.config import AppConfig, AppPaths, save_config_and_secrets


@pytest.fixture
def settings_paths(tmp_path, monkeypatch):
    for field, value in list(vars(AppPaths).items()):
        if isinstance(value, Path):
            monkeypatch.setattr(AppPaths, field, tmp_path if field == "ROOT" else tmp_path / value.name)
    return AppPaths.CONFIG, AppPaths.SECRETS


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("failed_document", ["CONFIG", "SECRETS"])
def test_chmod_failure_after_replacement_restores_both_files(
    settings_paths, monkeypatch, existing, failed_document,
):
    config_path, secrets_path = settings_paths
    originals = {config_path: b'{"targetDir":"/before"}', secrets_path: b'{"token":"before"}'}
    if existing:
        for path, content in originals.items():
            path.write_bytes(content)
    chmod = Path.chmod
    failed_path = getattr(AppPaths, failed_document)

    def fail_live_chmod(path, *args, **kwargs):
        if path == failed_path:
            raise OSError("live chmod failed")
        return chmod(path, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", fail_live_chmod)
    with pytest.raises(OSError, match="live chmod failed"):
        save_config_and_secrets(AppConfig(targetDir="/after"), {"token": "after"})

    for path, original in originals.items():
        if existing:
            assert path.read_bytes() == original
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        else:
            assert not path.exists()
    assert not list(AppPaths.ROOT.glob(".*.settings.*"))
    assert not list(AppPaths.ROOT.glob(".*.restore.*"))


def test_failed_replace_removes_the_unpublished_secret_staging_file(settings_paths, monkeypatch):
    config_path, secrets_path = settings_paths
    config_path.write_bytes(b"old configuration")
    secrets_path.write_bytes(b"old secrets")
    replace = settings.os.replace

    def fail_secret_publish(source, target):
        if target == secrets_path:
            raise OSError("secret replace failed")
        return replace(source, target)

    monkeypatch.setattr(settings.os, "replace", fail_secret_publish)
    with pytest.raises(OSError, match="secret replace failed"):
        save_config_and_secrets(AppConfig(targetDir="/after"), {"token": "after"})
    assert config_path.read_bytes() == b"old configuration"
    assert secrets_path.read_bytes() == b"old secrets"
    assert not list(AppPaths.ROOT.glob(".*.settings.*"))


def test_successful_publication_replaces_both_files_privately(settings_paths):
    config_path, secrets_path = settings_paths
    for path in settings_paths:
        path.write_text("{}")
        path.chmod(0o644)
    save_config_and_secrets(AppConfig(targetDir="/after"), {"token": "after"})
    assert json.loads(config_path.read_text())["targetDir"] == "/after"
    assert json.loads(secrets_path.read_text()) == {"token": "after"}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in settings_paths)


@pytest.mark.parametrize("crash_after,first_reader", [("config.json", AppConfig), ("secrets.json", settings.CredentialStore)])
def test_process_exit_recovers_the_pair_before_either_reader(settings_paths, crash_after, first_reader):
    config_path, secrets_path = settings_paths
    save_config_and_secrets(AppConfig(targetDir="/original"), {"key": "original"})
    previous = [path.read_bytes() for path in settings_paths]
    child = """
import os, sys
from app.config import AppConfig, save_config_and_secrets
replace = os.replace
def interrupt(source, target):
    replace(source, target)
    if target.name == sys.argv[1]:
        os._exit(73)
os.replace = interrupt
save_config_and_secrets(AppConfig(targetDir="/new"), {"key": "new"})
"""
    child_result = subprocess.run([sys.executable, "-c", child, crash_after], env={
        **os.environ, "MEDIAAUTO_DATA_DIR": str(config_path.parent),
    })
    assert child_result.returncode == 73
    assert config_path.read_bytes() != previous[0]
    first_reader.load()
    assert [path.read_bytes() for path in (config_path, secrets_path)] == previous
    assert not list(config_path.parent.glob(".*settings*"))

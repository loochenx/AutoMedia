"""Code releases compare runtime meaning and preserve the live Compose bytes."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


SPEC = importlib.util.spec_from_file_location("nas_compose_guard",
    Path(__file__).parents[1] / "tools/nas_compose_guard.py")
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    root, staging = (tmp_path / name for name in ("production", "staging"))
    root.mkdir()
    staging.mkdir()
    runtime = {"name": "automedia", "services": {"automedia": {
        "image": "automedia", "ports": [{"target": 8098, "published": "8097"}],
        "volumes": [{"type": "bind", "source": str(root / "data"), "target": "/data"}],
        "environment": {"PASSWORD": "private $literal-secret"}, "cap_add": []}}}
    # The live resolved JSON escapes dollars for the next Compose parse.
    (root / "docker-compose.yml").write_text(json.dumps(runtime).replace("$", "$$"))
    (root / ".env").write_text("PASSWORD=private $literal-secret\n")
    (staging / "docker-compose.yml").write_text(
        "name: automedia\nservices:\n  automedia:\n    environment:\n      PASSWORD: '${PASSWORD}'\n")
    return root, staging, runtime


def renders(monkeypatch, values):
    calls = []
    pending = iter(values)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(next(pending)), stderr="")

    monkeypatch.setattr(guard.subprocess, "run", run)
    return calls


def test_equivalent_template_freezes_private_live_bytes_without_changing_production(inputs, monkeypatch):
    root, staging, runtime = inputs
    original = (root / "docker-compose.yml").read_bytes()
    candidate = copy.deepcopy(runtime)
    candidate["services"]["automedia"]["environment"]["AUTOMEDIA_ADMIN_USERNAME"] = "automedia"
    snapshot = copy.deepcopy(candidate)
    assert guard.effective_config(candidate) != snapshot
    assert candidate == snapshot
    calls = renders(monkeypatch, [runtime, candidate])
    guard.freeze(root, staging)
    assert (root / "docker-compose.yml").read_bytes() == original
    assert (staging / "docker-compose.yml").read_bytes() == original
    assert (staging / "docker-compose.yml").stat().st_mode & 0o777 == 0o600
    assert len(calls) == 2
    for (command, kwargs), compose in zip(calls, [root, staging], strict=True):
        assert command == ["docker", "compose", "--project-name", "automedia",
            "--project-directory", str(root), "--env-file", str(root / ".env"),
            "-f", str(compose / "docker-compose.yml"), "config", "--format", "json"]
        assert kwargs == {"capture_output": True, "text": True, "check": False}


@pytest.mark.parametrize("field,value", [
    ("ports", [{"target": 8098, "published": "9999"}]),
    ("volumes", [{"type": "bind", "source": "/another-data", "target": "/data"}]),
    ("environment", {"PASSWORD": "changed-private-secret"}),
    ("environment", {"PASSWORD": "private $literal-secret", "AUTOMEDIA_ADMIN_USERNAME": "other"}),
    ("image", "unexpected-image"),
    ("cap_add", ["NET_ADMIN"]),
])
def test_any_runtime_difference_rejects_before_freezing(inputs, monkeypatch, field, value):
    root, staging, runtime = inputs
    candidate = copy.deepcopy(runtime)
    candidate["services"]["automedia"][field] = value
    original = (staging / "docker-compose.yml").read_bytes()
    renders(monkeypatch, [runtime, candidate])
    with pytest.raises(RuntimeError, match="runtime configuration differs") as error:
        guard.freeze(root, staging)
    assert "secret" not in str(error.value)
    assert (staging / "docker-compose.yml").read_bytes() == original


@pytest.mark.parametrize("returncode,output", [(1, "private-secret"), (0, "private-secret"), (0, "[]")])
def test_failed_render_does_not_expose_private_diagnostics(inputs, monkeypatch, returncode, output):
    root, staging, _ = inputs
    original = (staging / "docker-compose.yml").read_bytes()
    monkeypatch.setattr(guard.subprocess, "run", lambda *args, **kwargs:
        SimpleNamespace(returncode=returncode, stdout=output, stderr="private-secret"))
    with pytest.raises(RuntimeError) as error:
        guard.freeze(root, staging)
    assert "private-secret" not in str(error.value)
    assert (staging / "docker-compose.yml").read_bytes() == original


def test_live_compose_change_during_render_blocks_freeze(inputs, monkeypatch):
    root, staging, runtime = inputs
    original = (staging / "docker-compose.yml").read_bytes()
    calls = 0

    def run(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            (root / "docker-compose.yml").write_text("outside topology change")
        return SimpleNamespace(returncode=0, stdout=json.dumps(runtime), stderr="")

    monkeypatch.setattr(guard.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="changed during validation"):
        guard.freeze(root, staging)
    assert (staging / "docker-compose.yml").read_bytes() == original


def test_symlink_cannot_redirect_private_compose_write(inputs):
    root, staging, _ = inputs
    candidate = staging / "docker-compose.yml"
    candidate.unlink()
    candidate.symlink_to(root / "docker-compose.yml")
    with pytest.raises(RuntimeError, match="regular files"):
        guard.freeze(root, staging)


def test_existing_interrupted_freeze_is_preserved(inputs, monkeypatch):
    root, staging, runtime = inputs
    renders(monkeypatch, [runtime, runtime])
    original = (staging / "docker-compose.yml").read_bytes()
    temporary = staging / "docker-compose.yml.code-release-new"
    temporary.write_text("previous interrupted batch")
    with pytest.raises(FileExistsError):
        guard.freeze(root, staging)
    assert temporary.read_text() == "previous interrupted batch"
    assert (staging / "docker-compose.yml").read_bytes() == original

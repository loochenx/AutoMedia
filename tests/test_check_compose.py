"""Exercise Compose-check environment selection without a Docker daemon."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.fixture
def check_runtime(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "bin").mkdir()
    for filename in ("check.sh", "nas_compose_guard.py"):
        shutil.copy2(Path(__file__).parents[1] / "tools" / filename, tmp_path / "tools" / filename)
    docker = tmp_path / "bin/docker"
    docker.write_text("#!" + sys.executable + "\n" + '''
import json,os,pathlib,sys
args=sys.argv[1:]
path=pathlib.Path(args[args.index('-f')+1])
if not path.is_file(): sys.exit(1)
envfile=args[args.index('--env-file')+1]
fixture=os.environ.get('PANSOU_ENV_FILE')
record={'env_file':envfile,'project_dir':args[args.index('--project-directory')+1],
 'password':os.environ.get('AUTOMEDIA_ADMIN_PASSWORD'),'revision':os.environ.get('AUTOMEDIA_RUNTIME_IMAGE'),
 'pansou_env':fixture,'pansou_env_exists':bool(fixture and pathlib.Path(fixture).is_file())}
with open(os.environ['COMPOSE_CHECK_CAPTURE'],'a') as stream:stream.write(json.dumps(record)+'\\n')
if os.environ.get('COMPOSE_CHECK_FAILURE'):
 print('private-diagnostic-secret',file=sys.stderr);sys.exit(1)
print(json.dumps({'services':{'automedia':{'environment':{'PASSWORD':'private-rendered-secret'}}}}))
''')
    docker.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"],
           "COMPOSE_CHECK_CAPTURE": str(tmp_path / "calls.jsonl"),
           "AUTOMEDIA_ADMIN_PASSWORD": "inherited-dummy-password", "AUTOMEDIA_RUNTIME_IMAGE": "inherited-dummy-image"}
    return tmp_path, env


def run_check(root, env):
    return subprocess.run(["bash", str(root / "tools/check.sh"), "compose"],
                          capture_output=True, text=True, env=env, check=False)


def test_repository_check_uses_temporary_dummy_env_and_cleans_it(check_runtime):
    root, env = check_runtime
    (root / "compose.yaml").write_text("name: automedia\nservices: {}\n")
    (root / ".env").write_text("AUTOMEDIA_ADMIN_PASSWORD=private-unused-secret\n")
    result = run_check(root, env)
    assert result.returncode == 0
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    call, = calls
    assert call["env_file"] == "/dev/null" and call["project_dir"] == str(root)
    assert call["password"] == "check-only-password"
    assert call["revision"] == "docker.io/loochenx/automedia:latest"
    assert call["pansou_env_exists"]
    assert not Path(call["pansou_env"]).exists()
    assert "private" not in result.stdout + result.stderr


def test_frozen_runtime_check_uses_existing_env_and_removes_shell_overrides(check_runtime):
    root, env = check_runtime
    frozen = json.dumps({"name": "automedia", "services": {"automedia": {"image": "automedia"}}})
    (root / "docker-compose.yml").write_text(frozen)
    (root / "deploy").mkdir()
    (root / "deploy/automedia-runtime.compose.yml").write_text("name: automedia\n")
    (root / ".env").write_text("AUTOMEDIA_ADMIN_PASSWORD=private-runtime-secret\nexport AUTOMEDIA_RUNTIME_IMAGE=fixed-runtime-image\n")
    result = run_check(root, env)
    assert result.returncode == 0
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    assert len(calls) == 2
    for call in calls:
        assert call["env_file"] == str(root / ".env") and call["project_dir"] == str(root)
        assert call["password"] is None and call["revision"] is None
    assert (root / "docker-compose.yml").read_text() == frozen
    assert "private" not in result.stdout + result.stderr


def test_compose_error_does_not_print_private_diagnostics(check_runtime):
    root, env = check_runtime
    (root / "compose.yaml").write_text("name: automedia\n")
    result = run_check(root, {**env, "COMPOSE_CHECK_FAILURE": "true"})
    assert result.returncode != 0
    assert "Compose validation failed" in result.stderr
    assert "private" not in result.stdout + result.stderr


@pytest.mark.parametrize("brand", ["AutoMedia", "mediaauto"])
def test_managed_yaml_uses_existing_runtime_environment(check_runtime, brand):
    root, env = check_runtime
    frozen = f'# {brand} managed runtime Compose\nname: automedia\nservices: {{}}\n'
    (root / 'docker-compose.yml').write_text(frozen)
    (root / 'compose.yaml').write_text("name: automedia\n")
    (root / '.env').write_text('AUTOMEDIA_ADMIN_PASSWORD=private-runtime-secret\n')
    result = run_check(root, env)
    assert result.returncode == 0
    calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
    assert all(c['env_file'] == str(root / '.env') and c['password'] is None for c in calls)
    assert 'private' not in result.stdout + result.stderr


def test_current_compose_runs_three_services_and_tracks_latest_by_default():
    import yaml

    compose = yaml.safe_load((Path(__file__).parents[1] / "compose.yaml").read_text())
    services = compose["services"]
    assert set(services) == {"automedia", "drivemby-agent", "pansou"}
    assert services["automedia"]["image"] == "${AUTOMEDIA_RUNTIME_IMAGE:-docker.io/loochenx/automedia:latest}"
    assert services["automedia"]["pull_policy"] == "missing"
    assert services["drivemby-agent"]["environment"]["DRIVEMBY_URL"] == "https://drivemby.com"
    assert "8099" not in json.dumps(services)
    assert set(compose["volumes"]) == {"drivemby_agent_data", "pansou_data"}

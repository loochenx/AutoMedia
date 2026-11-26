"""Canonical Compose paths survive projections, crashes and hostile inputs."""
import copy
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('compose_file')


@pytest.fixture
def inputs(tmp_path):
    value = {'name': 'automedia', 'services': {'automedia': {'image': 'automedia:current',
        'environment': {'PASSWORD': '$$literal#秘密', 'BOOLEAN_WORD': 'on', 'DATE': '2026-10-28'},
        'volumes': ['/data:/data'], 'network_mode': 'bridge'}}}
    (tmp_path / 'docker-compose.yml').write_text(json.dumps(value))
    override = tmp_path / 'override.json'
    override.write_text(json.dumps({'services': {'automedia': {'image': 'sha256:' + 'a'*64, 'pull_policy': 'never'}}}))
    return tmp_path, value, override


def test_yaml_preserves_json_scalars_and_rejects_duplicates(module, inputs):
    _, value, _ = inputs
    assert module.load(module.dump(value)) == value
    assert module.load(b'services: {app: {environment: {FLAG: on, DATE: 2026-10-28}}}')['services']['app']['environment'] == {'FLAG': 'on', 'DATE': '2026-10-28'}
    for raw in (b'services: {}\nservices: {}', b'services: !!python/object:arbitrary {}', b'services: ['):
        with pytest.raises(ValueError):
            module.load(raw)


def test_projection_restores_original_bytes_on_success_and_error(module, inputs):
    root, value, override = inputs
    original = (root / 'docker-compose.yml').read_bytes()
    for fail in (False, True):
        try:
            with module.projection(root, override):
                current = module.load((root / 'docker-compose.yml').read_bytes())
                assert current['services']['automedia']['image'].startswith('sha256:')
                current['services']['automedia'].pop('pull_policy')
                current['services']['automedia']['image'] = value['services']['automedia']['image']
                assert current == value
                if fail:
                    raise RuntimeError('injected')
        except RuntimeError:
            assert fail
        assert (root / 'docker-compose.yml').read_bytes() == original
        assert not (root / '.compose-operation').exists()


@pytest.mark.parametrize('point', ['before', 'active', 'journal.json', 'docker-compose.yml'])
def test_killed_process_recovers_every_durable_boundary(module, inputs, point):
    root, _, override = inputs
    original = (root / 'docker-compose.yml').read_bytes()
    code = '''
import os,sys
from pathlib import Path
import compose_file as m
original=m.atomic
def crash(path,raw):
 original(path,raw)
 if path.name==sys.argv[3]:os._exit(17)
m.atomic=crash
with m.projection(Path(sys.argv[1]),Path(sys.argv[2])):os._exit(18)
'''
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(Path(module.__file__).parent), *sys.path])}
    result = subprocess.run([sys.executable, '-c', code, str(root), str(override), point], env=env)
    assert result.returncode == 17
    module.recover(root)
    assert (root / 'docker-compose.yml').read_bytes() == original
    assert not (root / '.compose-operation').exists()


def test_external_edit_is_preserved_as_conflict(module, inputs):
    root, _, override = inputs
    with pytest.raises(RuntimeError, match='changed_outside'):
        with module.projection(root, override):
            (root / 'docker-compose.yml').write_bytes(b'operator edit')
    assert (root / 'docker-compose.yml').read_bytes() == b'operator edit'
    assert (root / '.compose-operation/journal.json').exists()


@pytest.mark.parametrize('field', ['volumes', 'network_mode', 'environment', 'privileged'])
def test_override_cannot_change_runtime_permissions_or_data(module, inputs, field):
    root, _, override = inputs
    original = (root / 'docker-compose.yml').read_bytes()
    override.write_text(json.dumps({'services': {'automedia': {field: 'untrusted'}}}))
    with pytest.raises(ValueError, match='override_fields'):
        with module.projection(root, override):
            pytest.fail('unsafe override admitted')
    assert (root / 'docker-compose.yml').read_bytes() == original


def test_symlink_inputs_and_journal_are_not_followed(module, inputs):
    root, _, override = inputs
    target = root / 'elsewhere'
    target.write_bytes(b'keep')
    override.unlink()
    override.symlink_to(target)
    with pytest.raises(RuntimeError, match='unsafe'):
        with module.projection(root, override):
            pytest.fail('symlink admitted')
    (root / '.compose-operation').symlink_to(root / 'missing')
    with pytest.raises(RuntimeError, match='unsafe'):
        module.recover(root)
    assert target.read_bytes() == b'keep'


def test_actual_container_creation_uses_one_file_and_checks_rendered_meaning(module, inputs):
    controller = importlib.import_module('system_update_controller')
    root, value, override = inputs
    docker = controller.Docker(root, root / 'log')
    calls = []
    def call(*args, **kwargs):
        calls.append(args)
        if 'config' in args:
            current = module.load((root / 'docker-compose.yml').read_bytes())
            if args.count('-f') == 2:
                current = copy.deepcopy(current)
                current['services']['automedia'].update(module.load(override.read_bytes())['services']['automedia'])
            return json.dumps(current).encode()
        assert args.count('-f') == 1
        assert str(root / 'docker-compose.yml') in args
    docker.call = call
    docker.compose('up', '-d', 'automedia', override=override)
    assert module.load((root / 'docker-compose.yml').read_bytes()) == value
    assert len(calls) == 3
    calls.clear()
    def wrong(*args, **kwargs):
        if 'config' in args:
            return json.dumps(value if args.count('-f') == 2 else {'services': {}}).encode()
        pytest.fail('mismatched render started a container')
    docker.call = wrong
    with pytest.raises(RuntimeError, match='semantics_changed'):
        docker.compose('up', '-d', 'automedia', override=override)
    assert module.load((root / 'docker-compose.yml').read_bytes()) == value

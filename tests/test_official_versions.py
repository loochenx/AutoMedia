"""Official versions are tied to an image and read without live credentials."""
import importlib
import json
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('official_versions')


def metadata(image='sha256:official'):
    return {'Id': image, 'Config': {'Entrypoint': ['/usr/local/bin/drivemby-agent'], 'Cmd': None, 'Volumes': {'/data': {}}}}


class Docker:
    def __init__(self):
        self.calls = []
        self.payload = b'{"authed":false,"bound":false,"version":"0.3.5"}'
        self.current = {'Id': 'container1', 'Image': 'sha256:official', 'State': {'Running': True}}
        self.changed = False
        self.fail = False
        self.probe = None
        self.foreign = False

    def inspect(self, name):
        if name == 'mediaauto-drivemby-agent':
            row = self.current.copy()
            if self.changed and self.calls:
                row['Id'] = 'replacement'
            return row
        if self.probe:
            return self.probe
        raise subprocess.CalledProcessError(1, ['docker', 'inspect'])

    def call(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == 'run':
            label = args[args.index('--label') + 1].split('=', 1)
            self.probe = {'Config': {'Labels': {label[0]: 'other' if self.foreign else label[1]}}}
        if self.fail:
            raise subprocess.TimeoutExpired(['docker'], 8)
        return self.payload


def test_running_version_is_cached_by_immutable_image_and_not_container_name(module):
    docker, state = Docker(), {}
    reader = module.OfficialVersions(docker, state)
    assert reader.agent(metadata(), running=True) == 'v0.3.5'
    assert reader.agent(metadata(), running=True) == 'v0.3.5'
    assert reader.agent(metadata(), running=False) == 'v0.3.5'
    assert len(docker.calls) == 1
    docker.current['Image'] = 'sha256:next'
    docker.payload = b'{"version":"0.3.6"}'
    assert reader.agent(metadata('sha256:next'), running=True) == 'v0.3.6'
    assert len(docker.calls) == 2
    assert docker.calls[0][1]['max_bytes'] == 4096


@pytest.mark.parametrize('failure', ['replaced', 'stopped', 'wrong-image', 'timeout', 'invalid-version', 'bad-json'])
def test_failed_or_racing_live_lookup_cannot_claim_a_version(module, failure):
    docker, state = Docker(), {}
    if failure == 'replaced': docker.changed = True
    elif failure == 'stopped': docker.current['State']['Running'] = False
    elif failure == 'wrong-image': docker.current['Image'] = 'different'
    elif failure == 'timeout': docker.fail = True
    elif failure == 'invalid-version': docker.payload = json.dumps({'version': 'a' * 40}).encode()
    elif failure == 'bad-json': docker.payload = b'not json'
    assert module.OfficialVersions(docker, state).agent(metadata(), running=True) is None
    assert state['officialVersionCache'] == {}


def test_candidate_probe_is_bounded_isolated_and_self_removing(module):
    docker = Docker()
    assert module.OfficialVersions(docker, {}).agent(metadata(), running=False) == 'v0.3.5'
    args, kwargs = docker.calls[0]
    assert args[:2] == ('run', '--rm')
    assert args[args.index('--network') + 1] == 'none'
    assert args[args.index('--user') + 1] == '1000:1001'
    assert '--read-only' in args and '--pids-limit' in args
    assert not any(arg in ('-v', '--volume', '-p', '--publish', '--mount') for arg in args)
    assert kwargs['timeout'] == 40 and kwargs['max_bytes'] == 4096
    assert 'kill -KILL' in args[-1] and 'attempt" -lt 20' in args[-1]
    assert all('agent.json' not in arg and 'docker.sock' not in arg for arg in args)


@pytest.mark.parametrize('foreign', [False, True])
def test_failed_candidate_cleanup_only_removes_its_own_probe(module, foreign):
    docker = Docker()
    docker.fail, docker.foreign = True, foreign
    # A cleanup failure is reported as unavailable metadata, never as a version.
    assert module.OfficialVersions(docker, {}).agent(metadata(), running=False) is None
    removes = [args for args, _ in docker.calls if args[0] == 'rm']
    assert bool(removes) is not foreign


def test_candidate_contract_change_does_not_launch_unknown_entrypoint(module):
    docker = Docker()
    candidate = metadata()
    candidate['Config']['Entrypoint'] = ['/unknown']
    assert module.OfficialVersions(docker, {}).agent(candidate, running=False) is None
    assert not docker.calls


def test_status_refresh_does_not_launch_uncached_candidate_probes(module):
    docker = Docker()
    assert module.OfficialVersions(docker, {}).agent(metadata(), running=False, probe=False) is None
    assert not docker.calls

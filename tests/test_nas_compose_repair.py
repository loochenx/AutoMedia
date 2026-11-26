"""Same-image repair is fenced, resumable and preserves runtime contracts."""
import copy
import fcntl
import importlib
import json
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    module = importlib.import_module('nas_compose_repair')
    root, work, media = (tmp_path / name for name in ('root', 'work', 'media'))
    for path in (root / 'data', work / 'private', work / 'channel/status', work / 'channel/requests', media):
        path.mkdir(parents=True)
    (root / 'data/strm-sign.key').write_bytes(b'x'*32)
    (root / '.env').write_bytes(b'PASSWORD=literal\n')
    (work / 'private/state.json').write_text(json.dumps({'handled': [], 'transaction': None, 'status': {'available': True}}))
    config = {'name': 'automedia', 'services': {s: {'image': 'accepted:'+s} for s in module.NAMES}}
    (root / 'docker-compose.yml').write_text(json.dumps(config))
    class Docker:
        def __init__(self):
            self.calls = []
            self.crash = None
            self.sequence = 0
            self.containers = {name: {'Id': s+'-original', 'Image': 'sha256:'+str(i)*64,
                'State': {'Running': True}, 'Mounts': [], 'HostConfig': {'NetworkMode': 'bridge'},
                'Config': {'Image': 'accepted:'+s, 'Env': ['TOKEN=preserved'], 'Cmd': ['legacy'] if s == 'update-controller' else None,
                    'Labels': {'com.docker.compose.project.config_files': str(root / 'docker-compose.yml')+',deleted.json'}}}
                for i, (s, name) in enumerate(module.NAMES.items(), 1)}
        def inspect(self, name): return copy.deepcopy(self.containers[name])
        def image(self, name): return {'Id': name}
        def call(self, *args, **kwargs):
            self.calls.append(args)
            if 'config' in args:
                return json.dumps(module.load((root / 'docker-compose.yml').read_bytes())).encode()
            return b''
        def ready(self, name): assert self.containers[name]['State']['Running']
        def compose(self, *args, override=None):
            self.calls.append(('compose', *args))
            if args[0] in {'stop', 'start'}:
                for s in args[1:]: self.containers[module.NAMES[s]]['State']['Running'] = args[0] == 'start'
            if args[0] == 'up':
                s = args[-1]
                current = self.containers[module.NAMES[s]]
                value = json.loads(override.read_bytes())['services'][s]
                self.sequence += 1
                current['Id'] = s+'-replacement-'+str(self.sequence)
                current['Image'] = value['image']
                current['State']['Running'] = True
                current['Config']['Labels']['com.docker.compose.project.config_files'] = str(root / 'docker-compose.yml')
                if s == 'update-controller': current['Config']['Cmd'] = []
                if s == 'drivemby-size-relay': current['HostConfig']['NetworkMode'] = 'container:'+self.containers[module.AGENT_NAME]['Id']
                if s == self.crash:
                    self.crash = None
                    raise SystemExit('process terminated after replacement')
    docker = Docker()
    owner = module.Controller(root, work, media, docker=docker)
    monkeypatch.setattr(module.Release, 'require_idle', lambda _: None)
    monkeypatch.setattr(module.AgentGroup, 'identity', lambda _: 'identity')
    monkeypatch.setattr(module.AgentGroup, 'ready', lambda _, expected: expected == 'identity')
    repair = module.Repair(owner, str(uuid4()))
    return module, repair, docker


@pytest.mark.parametrize('crash', [None, 'drivemby-agent', 'drivemby-size-relay', 'pansou', 'automedia', 'update-controller'])
def test_repair_preserves_images_identity_and_contract_after_restart(prepared, crash):
    module, repair, docker = prepared
    images = {s: docker.inspect(n)['Image'] for s, n in module.NAMES.items()}
    docker.crash = crash
    if crash:
        with pytest.raises(SystemExit): repair.run()
    result = repair.run()
    assert result['phase'] == 'verified'
    assert images == {s: docker.inspect(n)['Image'] for s, n in module.NAMES.items()}
    assert (repair.owner.root / 'docker-compose.yml').read_bytes().startswith(b'# AutoMedia managed runtime Compose\n')
    assert (repair.owner.root / 'data/strm-sign.key').read_bytes() == b'x'*32
    assert all(docker.inspect(n)['State']['Running'] for n in module.NAMES.values())
    assert not any(c[0] in {'pull', 'tag', 'build'} or 'prune' in c or 'down' in c for c in docker.calls)
    before = len(docker.calls)
    repair.run()
    assert not any(c[0] == 'compose' for c in docker.calls[before:])


@pytest.mark.parametrize('pending', ['transaction', 'run', 'request'])
def test_pending_update_blocks_repair_before_any_container_is_stopped(prepared, pending):
    _, repair, docker = prepared
    state = json.loads(repair.owner.state_path.read_bytes())
    if pending == 'transaction': state['transaction'] = {'kind': 'suite'}
    if pending == 'run': state['status']['run'] = {'phase': 'pulling'}
    if pending == 'request': (repair.owner.channel / 'requests/request.json').write_bytes(b'queued')
    repair.owner.state_path.write_text(json.dumps(state))
    with pytest.raises(RuntimeError, match='update_pending'): repair.run()
    assert not any(c[0] == 'compose' for c in docker.calls)


def test_external_config_change_is_not_overwritten_on_resume(prepared):
    _, repair, docker = prepared
    docker.crash = 'drivemby-agent'
    with pytest.raises(SystemExit): repair.run()
    target = repair.owner.root / 'docker-compose.yml'
    target.write_bytes(b'operator edits')
    with pytest.raises(RuntimeError, match='inputs_changed'): repair.run()
    assert target.read_bytes() == b'operator edits'
    assert repair.path.exists()


def test_controller_leaves_requests_queued_while_repair_owns_fence(prepared):
    _, repair, _ = prepared
    path = repair.owner.channel / 'requests/request.json'
    path.write_bytes(b'pending request')
    with (repair.owner.root / '.compose-repair.lock').open('a') as fence:
        fcntl.flock(fence, fcntl.LOCK_EX)
        assert repair.owner.consume() is False
        assert path.read_bytes() == b'pending request'


def test_external_repair_helper_uses_installed_image_and_audited_permissions(prepared):
    module, repair, docker = prepared
    current = docker.containers[module.NAMES['update-controller']]
    current['HostConfig']['GroupAdd'] = ['994']
    targets = [str(repair.owner.root), str(repair.owner.work), '/var/run/docker.sock', '/registry']
    current['Mounts'] = [{'Type': 'bind', 'Source': str(repair.owner.work / 'registry') if target == '/registry' else target,
        'Destination': target, 'RW': target != '/registry'} for target in targets]
    value = module.launch(repair.owner)
    command = next(c for c in docker.calls if c[:2] == ('run', '-d'))
    assert value['helper'] == module.HELPER
    assert command[command.index('--entrypoint') + 1] == 'python'
    assert current['Image'] in command
    assert command[command.index(current['Image']) + 1:] == ('/controller/nas_compose_repair.py', 'execute',
        '--id', value['id'], '--root', str(repair.owner.root), '--work', str(repair.owner.work), '--media', str(repair.owner.media))
    assert command[command.index('--restart') + 1] == 'unless-stopped'
    assert command[command.index('--cap-drop') + 1] == 'ALL'
    assert '--rm' not in command and '--privileged' not in command


def test_partial_preparation_can_resume_before_any_live_mutation(prepared):
    _, repair, _ = prepared
    repair.batch.mkdir()
    (repair.batch / 'before').write_bytes(b'interrupted preparation')
    assert repair.run()['phase'] == 'verified'


def test_equivalent_docker_serialization_still_checks_real_permissions(prepared):
    module, _, docker = prepared
    before = docker.inspect(module.AGENT_NAME)
    after = copy.deepcopy(before)
    before['HostConfig'].update(CapAdd=['CAP_DAC_OVERRIDE'], CapDrop=['ALL'], SecurityOpt=['no-new-privileges:true'])
    after['HostConfig'].update(CapAdd=['DAC_OVERRIDE'], CapDrop=['CAP_ALL'], SecurityOpt=['no-new-privileges=true'], GroupAdd=[], Dns=[], ExtraHosts=[], Devices=[], Tmpfs={}, PortBindings={})
    after['Config'].update(Cmd=[], Healthcheck={}, ExposedPorts={}, Entrypoint=[], WorkingDir='')
    assert module.contract(before, 'drivemby-agent') == module.contract(after, 'drivemby-agent')
    after['HostConfig']['CapAdd'].append('NET_ADMIN')
    assert module.contract(before, 'drivemby-agent') != module.contract(after, 'drivemby-agent')

"""Exercise the external update owner without access to a Docker daemon."""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

from app.contracts.system_updates import UpdateComponent, UpdateRequest, UpdateRun, UpdateStep
from app.services.system_updates import SystemUpdates


def image(number):
    return 'sha256:' + str(number) * 64


@pytest.fixture
def controller_module(monkeypatch):
    tools = Path(__file__).parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('system_update_controller', tools / 'system_update_controller.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeDocker:
    def __init__(self, module):
        self.module = module
        self.calls = []
        self.revision = 'a' * 40
        self.images = {}
        self.containers = {}
        self.fail_health = False
        self.fail_recovery = False
        for i, (service, name) in enumerate(module.NAMES.items(), 1):
            self.images[image(i)] = {'Id': image(i), 'Config': {'Env': [], 'Labels': {}}}
            self.containers[name] = {'Image': image(i), 'Config': {'Image': service + ':old'}, 'State': {'Running': True}}
        self.images[module.PANSOU_IMAGE] = {'Id': image(5), 'Config': {'Labels': {}}}
        normal = {'Id': image(6), 'Config': {'Env': [], 'Labels': {'org.opencontainers.image.revision': self.revision}}}
        self.images[image(6)] = normal
        self.images[image(7)] = {
            'Id': image(7), 'Config': {'Env': ['AUTOMEDIA_DISABLE_WORKER=true', 'AUTOMEDIA_ASSET_DELIVERY_HOLD=true', 'AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD=true'],
                                    'Labels': {'org.opencontainers.image.revision': self.revision}}}
        self.images[image(5)] = self.images[module.PANSOU_IMAGE]

    def inspect(self, name):
        return self.containers[name]

    def image(self, name):
        return self.images[name]

    def call(self, *args, **kwargs):
        self.calls.append(tuple(map(str, args)))
        return b''

    def compose(self, *args, override=None):
        self.calls.append(('compose', *args))
        assert args[-1] == 'pansou'
        if args[0] == 'stop':
            self.containers['pansou-app']['State']['Running'] = False
        elif args[0] == 'up':
            config = json.loads(override.read_text())['services']['pansou']
            assert config['pull_policy'] == 'never'
            self.containers['pansou-app']['Image'] = config['image']
            self.containers['pansou-app']['State']['Running'] = True

    def ready(self, name):
        if self.fail_health and self.containers[name]['Image'] == image(5):
            raise RuntimeError('candidate unhealthy')
        if self.fail_recovery:
            raise RuntimeError('recovery unavailable')


@pytest.fixture
def prepared(tmp_path, controller_module, monkeypatch):
    root, work, media = (tmp_path / name for name in ('live', 'updates', 'media'))
    for folder in (root, media, work / 'channel/status', work / 'channel/requests'):
        folder.mkdir(parents=True)
    docker = FakeDocker(controller_module)
    owner = controller_module.Controller(root, work, media, docker=docker)
    monkeypatch.setattr(owner, 'wait_idle', lambda: None)
    return owner, docker, controller_module


def request(operation='check', services=None, automatic=None):
    return UpdateRequest(id=uuid4(), operation=operation, services=services or [], automatic=automatic, createdAt=datetime.now(timezone.utc))


def automation_components(module):
    return [UpdateComponent(id=service, name=service, currentVersion='old', latestVersion='new', source='fixture',
                            canUpdate=True, updateAvailable=True, automatic=True)
            for service in [*module.SUITE, 'pansou', 'drivemby-agent']]


def test_existing_installation_keeps_suite_automation_off(prepared):
    owner, docker, module = prepared
    owner.status.components = automation_components(module)
    owner.persist()
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.heartbeat()
    status = SystemUpdates(owner.channel).status()
    assert status.suiteAutomatic is False and status.automatic is True
    assert all(not c.automatic for c in restarted.status.components if c.id in module.SUITE)
    assert next(c for c in restarted.status.components if c.id == 'pansou').automatic


def test_suite_and_pansou_policies_are_independent_and_survive_restart(prepared):
    owner, docker, module = prepared
    owner.status.components = automation_components(module)
    owner.execute(request('policy', list(module.SUITE), automatic=True))
    assert owner.status.run.phase == 'succeeded' and owner.suite_automatic
    assert owner.status.automatic
    assert not next(c for c in owner.status.components if c.id == 'drivemby-agent').automatic
    owner.execute(request('policy', automatic=False))
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert restarted.suite_automatic and not restarted.status.automatic
    assert all(c.automatic for c in restarted.status.components if c.id in module.SUITE)
    assert not next(c for c in restarted.status.components if c.id == 'pansou').automatic
    restarted.heartbeat()
    assert SystemUpdates(owner.channel).status().suiteAutomatic is True
    restarted.execute(request('policy', list(module.SUITE), automatic=False))
    assert not restarted.suite_automatic and not restarted.status.automatic
    assert docker.calls == []


@pytest.mark.parametrize(('suite', 'pansou'), [(False, False), (False, True), (True, False), (True, True)])
def test_automatic_selection_keeps_the_suite_atomic_and_agent_excluded(prepared, suite, pansou):
    owner, _, module = prepared
    owner.state['suiteAutomatic'] = suite
    owner.status.automatic = pansou
    owner.status.components = automation_components(module)
    # A single changed component still selects the complete suite.
    for component in owner.status.components:
        if component.id in module.SUITE and component.id != 'automedia':component.updateAvailable = False
    assert owner.automatic_services() == ([*module.SUITE] if suite else []) + (['pansou'] if pansou else [])


@pytest.mark.parametrize('unready', ['missing', 'ineligible', 'unchanged'])
def test_unready_suite_never_prevents_an_eligible_pansou_update(prepared, unready):
    owner, _, module = prepared
    owner.state['suiteAutomatic'] = True
    owner.status.components = automation_components(module)
    if unready == 'missing':owner.status.components = [c for c in owner.status.components if c.id != 'update-controller']
    elif unready == 'ineligible':next(c for c in owner.status.components if c.id == 'update-controller').canUpdate = False
    else:
        for c in owner.status.components:
            if c.id in module.SUITE:c.updateAvailable = False
    assert owner.automatic_services() == ['pansou']


@pytest.mark.parametrize('checked', ['succeeded', 'failed', 'unavailable', 'passive'])
def test_daily_suite_automation_reuses_the_existing_update_executor(prepared, monkeypatch, checked):
    owner, _, module = prepared
    owner.state['suiteAutomatic'] = True
    owner.status.automatic = False
    owner.status.components = automation_components(module)
    requests = []
    def execute(value):
        requests.append(value)
        owner.status.run = UpdateRun(id=value.id, phase='failed' if checked == 'failed' else 'succeeded',
                                     services=value.services, startedAt=value.createdAt)
        if checked == 'unavailable':owner.status.available = False
        if checked == 'passive':owner.passive.set()
    monkeypatch.setattr(owner, 'execute', execute)
    owner.daily_check()
    assert [r.operation for r in requests] == (['check', 'update'] if checked == 'succeeded' else ['check'])
    if checked == 'succeeded':
        assert requests[1].services == list(module.SUITE)
        assert requests[0].id != requests[1].id


def test_legacy_verified_cleanup_retains_current_compatible_runtime(prepared):
    owner, docker, _ = prepared
    identifier = uuid4()
    owner.status.run = UpdateRun(id=identifier, services=['automedia'], phase='cleaning', startedAt=datetime.now(timezone.utc))
    batch = owner.private/str(identifier);batch.mkdir()
    owner.state['transaction'] = {'kind':'automedia','verified':True,'previous':image(1),'hold':image(7)}
    owner.cleanup(batch, [image(1),image(7)])
    assert not batch.exists()
    assert ('image','rm',image(1)) in docker.calls
    assert ('image','rm',image(7)) not in docker.calls


def test_manual_pansou_update_is_pinned_healthy_and_cleans_only_recorded_images(prepared):
    owner, docker, module = prepared
    owner.execute(request('update', ['pansou']))
    assert owner.status.run.phase == 'succeeded'
    assert docker.containers['pansou-app']['Image'] == image(5)
    assert ('image', 'rm', image(2)) in docker.calls
    assert not any('prune' in command or 'down' in command for command in docker.calls)
    assert owner.state['transaction'] is None
    assert list(owner.private.glob('????????-????-????-????-????????????')) == []
    state = SystemUpdates(owner.channel).status()
    assert state.run.phase == 'succeeded' and state.available
    assert next(item for item in state.components if item.id == 'pansou').automatic
    assert all(not item.canUpdate for item in state.components if item.id.startswith('drivemby'))
    assert next(item for item in state.components if item.id == 'automedia').automatic is False


def test_pansou_failure_recovers_old_image_without_rewinding_data(prepared):
    owner, docker, _ = prepared
    docker.fail_health = True
    owner.execute(request('update', ['pansou']))
    assert owner.status.run.phase == 'failed'
    assert owner.status.available
    assert docker.containers['pansou-app']['Image'] == image(2)
    assert owner.state['transaction'] is None
    assert list(owner.private.glob('*/pansou/pansou-data'))
    assert not any(command[:2] == ('image', 'rm') for command in docker.calls)


def test_failed_recovery_is_visible_and_retried_after_owner_restart(prepared):
    owner, docker, module = prepared
    docker.fail_health = docker.fail_recovery = True
    owner.execute(request('update', ['pansou']))
    assert owner.status.available is False
    assert owner.state['transaction']
    docker.fail_recovery = False
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.recover_interrupted()
    assert restarted.status.available
    assert restarted.status.run.phase == 'failed'
    assert restarted.state['transaction'] is None
    assert docker.containers['pansou-app']['Image'] == image(2)


def test_verified_update_interrupted_during_cleanup_does_not_roll_back(prepared):
    owner, docker, module = prepared
    update = request('update', ['pansou'])
    owner.status.run = UpdateRun(id=update.id, services=['pansou'], phase='cleaning', startedAt=update.createdAt)
    (owner.private / str(update.id)).mkdir()
    docker.containers['pansou-app']['Image'] = image(5)
    owner.save_transaction({'kind': 'pansou', 'previous': image(2), 'candidate': image(5), 'verified': True})
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.recover_interrupted()
    assert restarted.status.run.phase == 'succeeded'
    assert docker.containers['pansou-app']['Image'] == image(5)
    assert not any(command[0] == 'compose' for command in docker.calls)


def test_policy_survives_restart_without_recreating_containers(prepared):
    owner, docker, module = prepared
    owner.status.components = [UpdateComponent(id=service, name=service, currentVersion='old', source='official',
                                               canUpdate=True, automatic=True) for service in ('drivemby-agent', 'pansou')]
    owner.execute(request('policy', automatic=False))
    assert owner.status.run.phase == 'succeeded'
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert restarted.status.automatic is False
    assert [item.id for item in restarted.status.components] == ['pansou']
    assert not restarted.status.components[0].automatic
    assert not any(command[0] == 'compose' for command in docker.calls)


def test_request_file_is_consumed_exactly_once_across_owner_restart(prepared):
    owner, docker, module = prepared
    owner.heartbeat()
    accepted = SystemUpdates(owner.channel).submit('check')
    original = (owner.channel / 'requests/request.json').read_bytes()
    assert owner.consume()
    count = len(docker.calls)
    assert str(accepted.requestId) in owner.state['handled']
    # Simulate an unlink that was not durable before a process exit.
    (owner.channel / 'requests/request.json').write_bytes(original)
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert restarted.consume()
    assert len(docker.calls) == count
    assert not (owner.channel / 'requests/request.json').exists()


def test_expired_request_has_a_terminal_receipt_before_removal(prepared):
    owner, docker, module = prepared
    owner.heartbeat()
    bridge = SystemUpdates(owner.channel)
    accepted = bridge.submit("check", request_id=uuid4())
    path = owner.channel / "requests/request.json"
    expired = UpdateRequest.model_validate_json(path.read_bytes())
    expired.createdAt -= timedelta(days=2)
    path.write_text(expired.model_dump_json())
    assert owner.consume()
    assert not docker.calls
    # Simulate a crash between terminal publication and unlink.
    path.write_text(expired.model_dump_json())
    assert bridge.request_status(accepted.requestId).run.phase == "failed"
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert restarted.consume()
    assert not docker.calls
    restarted.execute(request("policy", automatic=False))
    receipt = bridge.request_status(accepted.requestId)
    assert receipt.state == "finished" and receipt.operation == "check"
    assert receipt.run.phase == "failed" and "未执行" in receipt.run.message


@pytest.mark.parametrize('invalid', ['command', 'unknown_target', 'naive_time', 'symlink', 'oversize'])
def test_untrusted_channel_cannot_request_arbitrary_docker_operations(prepared, invalid, tmp_path):
    owner, docker, _ = prepared
    path = owner.channel / 'requests/request.json'
    payload = request('update', ['pansou']).model_dump(mode='json')
    if invalid == 'command':
        payload['command'] = 'docker system prune'
    elif invalid == 'unknown_target':
        payload['services'] = ['other-project']
    elif invalid == 'naive_time':
        payload['createdAt'] = '2026-10-26T22:00:00'
    if invalid == 'symlink':
        target = tmp_path / 'external'
        target.write_text(json.dumps(payload))
        path.symlink_to(target)
    else:
        path.write_text('x' * 5000 if invalid == 'oversize' else json.dumps(payload))
    assert owner.consume() is False
    assert not docker.calls
    assert not path.exists()


def test_release_lock_prevents_updates_from_racing_manual_deployment(prepared):
    import fcntl
    owner, docker, _ = prepared
    with (owner.root / '.release.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner.execute(request('update', ['pansou']))
    assert owner.status.run.phase == 'failed'
    assert not docker.calls
    assert owner.state['retryAt']


def test_missing_private_registry_permission_keeps_public_updates_available(prepared, monkeypatch):
    owner, docker, module = prepared
    attempted=[]
    def denied_catalog(*args, **kwargs):
        attempted.append(kwargs['pull'])
        raise subprocess.CalledProcessError(1, ['docker'])
    monkeypatch.setattr(module, 'load_catalog', denied_catalog)
    owner.execute(request())
    assert attempted == [True]
    assert owner.status.run.phase == 'succeeded'
    assert next(item for item in owner.status.components if item.id == 'pansou').canUpdate
    unavailable = next(item for item in owner.status.components if item.id == 'automedia')
    assert not unavailable.canUpdate and unavailable.reason
    reason = owner.catalog_error
    owner.refresh(pull=False)
    assert owner.catalog_error == reason and attempted == [True]
    restored = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restored.refresh(pull=False)
    assert restored.catalog_error == reason and attempted == [True]


@pytest.mark.parametrize('failure', [False, True, 'busy', 'switch_busy', 'switch_busy_forever', 'switch_started_busy'])
def test_automedia_upgrade_reuses_release_checks_and_preserves_live_deployment(prepared, tmp_path, monkeypatch, failure):
    owner, docker, module = prepared
    from release_bundle import pack
    source = tmp_path / 'source'
    for name in ('app/main.py', 'tools/nas_release.py', 'WebFrontend/dist/index.html'):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('new source')
    payload = tmp_path / 'release.tar.gz'
    pack(source, payload)
    (owner.root / 'docker-compose.yml').write_text('private frozen topology')
    (owner.root / '.env').write_text('PRIVATE=unchanged')
    events = []
    original = docker.call
    def call(*args, **kwargs):
        if args[0] == 'cp' and str(args[1]).endswith(':/opt/automedia/release.tar.gz'):
            Path(args[2]).write_bytes(payload.read_bytes())
        return original(*args, **kwargs)
    monkeypatch.setattr(docker, 'call', call)

    def prepare(root, staging, backup, candidate, hold):
        events.append('prepare')
        assert candidate == image(6) and hold == image(7)
        assert (staging / 'docker-compose.yml').read_bytes() == (root / 'docker-compose.yml').read_bytes()
        assert (staging / '.env').read_bytes() == (root / '.env').read_bytes()
        backup.mkdir()
        (backup / 'state.json').write_text(json.dumps({'backup_started': True}))
        return {'base_image': image(1)}

    class Release:
        def __init__(self, backup, *, progress=None):
            self.state_path = backup / 'state.json'
            self.progress = progress
        def verify(self, media):
            events.append('verify')
            if self.progress:
                self.progress('normal_probe', '验证正常镜像')
            assert media == owner.media
            if failure == 'busy' and events.count('verify') == 1:
                self.state_path.write_text(json.dumps({'backup_started': False}))
                raise module.ReleaseBusy('worker queued during preflight')
            if failure is True:
                raise RuntimeError('isolated migration rejected')
            self.state_path.write_text(json.dumps({'backup_started': True, 'verified': True, 'switch_started': False}))
        def switch(self):
            events.append('switch')
            if failure == 'switch_started_busy':
                self.state_path.write_text(json.dumps({'verified': True, 'switch_started': True}))
                raise module.ReleaseBusy('cutover has already begun')
            if failure == 'switch_busy_forever' or (failure == 'switch_busy' and events.count('switch') == 1):
                raise module.ReleaseBusy('scheduler queued before cutover')
            docker.containers['automedia']['Image'] = image(6)
        def recover(self):
            events.append('recover-current-data')

    monkeypatch.setattr(module, 'prepare', prepare)
    monkeypatch.setattr(module, 'Release', Release)
    # The component primitive is reused inside the suite, whose delegation is
    # exercised separately. Verify its migration/data semantics directly here.
    accepted = request('update', ['automedia'])
    owner.status.run = UpdateRun(id=accepted.id, services=['automedia'], phase='validating', startedAt=accepted.createdAt)
    batch = owner.private / str(accepted.id)
    batch.mkdir()
    try:
        owner.update_automedia(batch, pinned={"normal": image(6), "hold": image(7)})
        owner.finish(True, 'done')
    except RuntimeError:
        owner.finish(False, 'failed')
    failed = failure is True or failure in {'switch_busy_forever', 'switch_started_busy'}
    assert owner.status.run.phase == ('failed' if failed else 'succeeded')
    expected = {
        'busy': ['prepare', 'verify', 'prepare', 'verify', 'switch'],
        'switch_busy': ['prepare', 'verify', 'switch', 'switch'],
        'switch_busy_forever': ['prepare', 'verify', 'switch', 'switch', 'switch'],
        'switch_started_busy': ['prepare', 'verify', 'switch', 'recover-current-data'],
    }.get(failure, ['prepare', 'verify', 'recover-current-data'] if failure is True else ['prepare', 'verify', 'switch'])
    assert events == expected
    assert (owner.root / '.env').read_text() == 'PRIVATE=unchanged'
    assert (owner.root / 'docker-compose.yml').read_text() == 'private frozen topology'
    assert owner.state['transaction'] is None
    assert not any('prune' in command for command in docker.calls)


def test_external_owner_does_not_import_http_runtime_or_credentials():
    import sys
    tools = Path(__file__).parents[1] / 'tools'
    code = (
        'import runpy,sys;'
        f'sys.path.insert(0,{str(tools)!r});'
        f'runpy.run_path({str(tools / "system_update_controller.py")!r});'
        'assert "fastapi" not in sys.modules;'
        'assert "app.config" not in sys.modules;'
        'assert "app.main" not in sys.modules'
    )
    subprocess.run([sys.executable, '-c', code], check=True)


def test_verified_but_unswitched_batch_does_not_attempt_needless_recovery(prepared, monkeypatch):
    owner, _, module = prepared
    update = request('update', ['automedia'])
    owner.status.run = UpdateRun(id=update.id, services=['automedia'], phase='updating', startedAt=update.createdAt)
    batch = owner.private / str(update.id)
    (batch / 'backup').mkdir(parents=True)
    state_path = batch / 'backup/state.json'
    state_path.write_text(json.dumps({'backup_started': True, 'verified': True, 'switch_started': False}))
    owner.save_transaction({'kind': 'automedia', 'verified': False})
    class Release:
        def __init__(self, backup):
            self.state_path = backup / 'state.json'
        def recover(self):
            pytest.fail('a verified, running original service needs no recovery')
    monkeypatch.setattr(module, 'Release', Release)
    owner.recover_transaction(batch)
    assert owner.state['transaction'] is None


@pytest.fixture
def official_agent(prepared, monkeypatch):
    from agent_group import AGENT_IMAGE
    owner, docker, module = prepared
    candidate = {'Id': image(8), 'Os': 'linux', 'Architecture': 'amd64',
                 'Config': {'Entrypoint': ['/usr/local/bin/drivemby-agent'], 'Volumes': {'/data': {}}, 'Cmd': None}}
    docker.images[AGENT_IMAGE] = docker.images[image(8)] = candidate
    docker.containers[module.AGENT_NAME]['Config']['Entrypoint'] = ['/usr/local/bin/drivemby-agent']
    docker.containers[module.AGENT_NAME]['HostConfig'] = {'CapAdd': ['DAC_OVERRIDE'], 'NetworkMode': 'bridge'}
    docker.containers[module.RELAY_NAME]['Config']['Entrypoint'] = ['/usr/local/sbin/automedia-relay-init.sh']
    actions = []

    class Group:
        def __init__(self, _docker, phase): self.owner = phase.__self__
        def identity(self): return 'stable-identity'
        def probe(self, candidate, batch, expected):
            assert self.owner.current_transaction()['switched'] is False
            actions.append(('probe', candidate))
            if fail.get('probe'): raise RuntimeError('probe failed')
        def switch(self, candidate, relay, expected, override):
            assert self.owner.current_transaction()['switched'] is True
            assert expected == 'stable-identity'
            actions.append(('switch', candidate, relay))
            if candidate == image(8) and fail.get('switch'): raise RuntimeError('switch failed')
            docker.containers[module.AGENT_NAME]['Image'] = candidate
        def cleanup_probe(self, batch): actions.append(('cleanup_probe',))
    fail = {}
    monkeypatch.setattr(module, 'AgentGroup', Group)
    return owner, docker, module, actions, fail


@pytest.mark.parametrize('selected', [['drivemby-agent'], ['drivemby-agent', 'pansou']])
def test_agent_is_rejected_before_pulling_or_switching_any_container(official_agent, selected):
    owner, docker, module, actions, _ = official_agent
    previous = docker.containers[module.AGENT_NAME]['Image']
    owner.execute(request('update', selected))
    assert owner.status.run.phase == 'failed'
    assert docker.containers[module.AGENT_NAME]['Image'] == previous
    assert not actions and not docker.calls
    assert owner.state['transaction'] is None


@pytest.mark.parametrize('switched', [False, True])
def test_legacy_agent_transaction_can_still_recover_after_restart(official_agent, switched):
    owner, docker, module, actions, _ = official_agent
    previous = docker.containers[module.AGENT_NAME]['Image']
    accepted = request('update', ['drivemby-agent'])
    owner.status.run = UpdateRun(id=accepted.id, phase='updating', services=accepted.services, startedAt=accepted.createdAt)
    batch = owner.private / str(accepted.id); batch.mkdir()
    material = batch / 'recovery'; material.write_text('retain')
    if switched: docker.containers[module.AGENT_NAME]['Image'] = image(8)
    owner.save_transaction({'kind': 'agent', 'previous': previous, 'relay': docker.containers[module.RELAY_NAME]['Image'],
                            'identity': 'stable-identity', 'switched': switched, 'verified': False})
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.recover_interrupted()
    assert restarted.status.run.phase == 'failed' and restarted.status.available
    assert docker.containers[module.AGENT_NAME]['Image'] == previous
    assert restarted.state['transaction'] is None and material.exists()
    switches = [item for item in actions if item[0] == 'switch']
    assert len(switches) == int(switched)
    assert not any(command[:2] == ('image', 'rm') for command in docker.calls)


@pytest.mark.parametrize('phase', ['pending', 'running', 'switched'])
def test_legacy_upstream_batch_skips_agent_without_blocking_pansou(official_agent, phase, monkeypatch):
    owner, docker, module, actions, _ = official_agent
    from upstream_batch import begin_upstreams
    with pytest.raises(ValueError, match='unavailable_update_target'):
        begin_upstreams(owner, {'drivemby-agent': image(8)})
    accepted = request('update', ['drivemby-agent', 'pansou'])
    owner.status.run = UpdateRun(id=accepted.id, phase='updating', services=accepted.services, startedAt=accepted.createdAt,
        steps=[UpdateStep(service='drivemby-agent', state='running' if phase == 'switched' else phase), UpdateStep(service='pansou')])
    batch = owner.private / str(accepted.id); batch.mkdir()
    material = batch / 'drivemby-agent'; material.mkdir(); (material / 'recovery').write_text('retain')
    owner.state['transaction'] = {'kind': 'upstreams', 'images': {'drivemby-agent': image(8), 'pansou': image(5)},
                                  'component': None, 'deferred': []}
    if phase == 'switched':
        docker.containers[module.AGENT_NAME]['Image'] = image(8)
        owner.state['transaction']['component'] = {'kind': 'agent', 'previous': image(3),
            'relay': docker.containers[module.RELAY_NAME]['Image'], 'identity': 'stable-identity',
            'switched': True, 'verified': False}
    owner.persist()
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    monkeypatch.setattr(restarted, 'wait_idle', lambda: None)
    restarted.recover_interrupted()
    assert restarted.status.available
    assert len([action for action in actions if action[0] == 'switch']) == int(phase == 'switched')
    assert docker.containers[module.AGENT_NAME]['Image'] == image(3)
    assert docker.containers['pansou-app']['Image']==image(5)
    assert {step.service:step.state for step in restarted.status.run.steps} == {
        'drivemby-agent': {'pending': 'skipped', 'running': 'failed', 'switched': 'recovered'}[phase], 'pansou': 'succeeded'}
    assert restarted.state['transaction'] is None
    assert (material / 'recovery').exists() == (phase != 'pending')


def test_refresh_reads_pansou_build_date_without_contacting_agent(prepared, monkeypatch):
    owner, docker, module = prepared
    docker.images[image(2)]['Created'] = '2026-10-08T15:12:14.334934537Z'
    docker.images[module.PANSOU_IMAGE]['Created'] = '2026-10-10T15:10:03Z'
    original = docker.inspect
    def inspect(name):
        assert name != module.AGENT_NAME
        return original(name)
    monkeypatch.setattr(docker, 'inspect', inspect)
    owner.state['officialVersionCache'] = {'legacy': 'v0.3.5'}
    owner.refresh(pull=True)
    items = {item.id: item for item in owner.status.components}
    assert 'drivemby-agent' not in items
    assert items['pansou'].currentVersion == 'Tag latest · 构建 2026-10-08'
    assert items['pansou'].latestVersion == 'Tag latest · 构建 2026-10-10'
    assert items['pansou'].updateAvailable is True
    assert owner.state['officialVersionCache'] == {'legacy': 'v0.3.5'}
    assert not any('drivemby-agent:latest' in str(call) for call in docker.calls)


def test_progress_survives_owner_restart_and_heartbeat_does_not_fake_progress(prepared, monkeypatch):
    from datetime import timedelta
    owner, docker, module = prepared
    accepted = request('update', ['pansou'])
    owner.status.run = UpdateRun(id=accepted.id, services=accepted.services, phase='queued', startedAt=accepted.createdAt)
    owner.phase('backing_up', '验证正常镜像', stage='normal_probe')
    details = SystemUpdates(owner.channel).status().runDetails
    initial = details.stageStartedAt
    progress_time = details.updatedAt
    future = progress_time + timedelta(seconds=20)
    monkeypatch.setattr('update_owner.now', lambda: future)
    owner.heartbeat()
    current = SystemUpdates(owner.channel).status(now=future)
    assert current.connected
    assert current.heartbeatAt > current.runDetails.updatedAt
    assert current.runDetails.stageStartedAt == initial
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.phase('backing_up', '验证恢复镜像', stage='hold_probe')
    assert restarted.run_details().stageStartedAt > initial
    raw = json.loads((owner.channel / 'status/current.json').read_bytes())
    assert set(raw) == {'protocol', 'heartbeatAt', 'status'}
    assert 'runDetails' not in raw['status'] and 'connected' not in raw['status']
    assert SystemUpdates(owner.channel).status(now=future).runDetails.stage == 'hold_probe'


def test_public_failure_keeps_original_stage_through_recovery_without_exception_text(prepared):
    from app.contracts.system_updates import UpdateStep
    owner, _, _ = prepared
    accepted = request('update', ['pansou'])
    owner.status.run = UpdateRun(id=accepted.id, services=accepted.services, phase='queued', startedAt=accepted.createdAt,
                                 steps=[UpdateStep(service='pansou', state='running')])
    owner.phase('backing_up', '验证恢复镜像', stage='hold_probe')
    owner.record_failure(RuntimeError('private-token-and-path'))
    owner.phase('recovering', '恢复服务')
    owner.finish(False, '本次更新未完成')
    status = SystemUpdates(owner.channel).status()
    assert status.runDetails.failure.code == 'verification_failed'
    assert status.runDetails.failure.phase == 'backing_up'
    assert status.runDetails.failure.stage == 'hold_probe'
    assert status.runDetails.failure.service == 'pansou'
    assert 'private-token-and-path' not in status.model_dump_json()


def test_failure_codes_are_actionable_and_private_diagnostics_are_not_projected(prepared):
    import errno
    from app.contracts.system_updates import UpdateStep
    from update_feedback import failure_for
    owner, _, module = prepared
    accepted = request('update', ['pansou'])
    run = UpdateRun(id=accepted.id, services=accepted.services, phase='checking', startedAt=accepted.createdAt,
                    steps=[UpdateStep(service='pansou', state='running')])
    for error, code in [
        (OSError(errno.ENOSPC, 'private-data'), 'storage_full'),
        (PermissionError('private-data'), 'permission_denied'),
        (subprocess.TimeoutExpired(['private-command'], 1), 'timeout'),
        (subprocess.CalledProcessError(1, ['docker', 'pull', 'private-registry']), 'download_failed'),
        (module.ReleaseBusy('private-task-name'), 'busy'),
        (ValueError('release_image_version_mismatch'), 'incompatible_release'),
        (RuntimeError('private-source-error'), 'source_unavailable'),
        (RuntimeError('update_interrupted'), 'interrupted'),
    ]:
        failure = failure_for(error, run, None)
        assert failure.code == code and failure.service == 'pansou'
        assert 'private-' not in failure.model_dump_json()


def test_wait_idle_does_not_hide_unexpected_runtime_failures(prepared, monkeypatch):
    owner, _, module = prepared
    accepted = request('update', ['pansou'])
    owner.status.run = UpdateRun(id=accepted.id, services=accepted.services, phase='queued', startedAt=accepted.createdAt)
    def invalid(_release):
        raise RuntimeError('unexpected quiescence error')
    monkeypatch.setattr(module.Release, 'require_idle', invalid)
    monkeypatch.setattr(module.time, 'sleep', lambda _seconds: pytest.fail('unexpected failures must not wait for idle timeout'))
    with pytest.raises(RuntimeError, match='unexpected quiescence'):
        module.Controller.wait_idle(owner)


@pytest.mark.parametrize('age,expected_pull', [(None, True), (0, False), (14, False), (16, True), (-1, True)])
def test_update_reuses_only_recent_checks_and_revalidates_locally(prepared, monkeypatch, age, expected_pull):
    from datetime import timedelta
    owner, _, _ = prepared
    owner.status.checkedAt = None if age is None else datetime.now(timezone.utc) - timedelta(minutes=age)
    pulls = []
    refresh = owner.refresh

    def record(*, pull):
        pulls.append(pull)
        refresh(pull=pull)

    monkeypatch.setattr(owner, 'refresh', record)
    owner.execute(request('update', ['pansou']))
    assert pulls[0] is expected_pull
    assert owner.status.run.phase == 'succeeded'


def test_explicit_check_always_refreshes_registry(prepared, monkeypatch):
    owner, _, _ = prepared
    owner.status.checkedAt = datetime.now(timezone.utc)
    pulls = []
    monkeypatch.setattr(owner, 'refresh', lambda *, pull: pulls.append(pull))
    owner.execute(request('check'))
    assert pulls == [True]


def test_finished_request_history_survives_a_new_run_without_exposing_private_state(prepared):
    owner, _, _ = prepared
    first = request('policy', automatic=False)
    owner.execute(first)
    owner.execute(request('policy', automatic=True))
    result = SystemUpdates(owner.channel).request_status(first.id)
    assert result.state == 'finished' and result.run.id == first.id
    assert result.operation == 'policy' and result.run.phase == 'succeeded'
    history = json.loads((owner.channel / 'status/request-history.json').read_bytes())
    assert history[-1]['run']['id'] == str(owner.status.run.id)
    assert set(history[-1]) == {'run', 'operation'}
    assert history[-1]['run']['steps'] == []


def test_channel_switch_forgets_old_target_persists_and_keeps_pansou(prepared):
    owner, docker, module = prepared
    owner.status.components = automation_components(module)
    owner.state['suiteAutomatic'] = True
    owner.state['catalogSnapshot'] = {'error': 'old'}
    owner.status.checkedAt = module.now()
    req = request('policy', list(module.SUITE), automatic=False).model_copy(update={'channel': 'beta'})
    owner.execute(req)
    assert owner.status.run.phase == 'succeeded'
    assert not owner.suite_automatic and owner.status.automatic
    assert owner.status.checkedAt is None and 'catalogSnapshot' not in owner.state
    assert all(not c.canUpdate and not c.latestVersion for c in owner.status.components if c.id in module.SUITE)
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    restarted.heartbeat()
    assert SystemUpdates(owner.channel).status().releaseChannel == 'beta'
    restarted.execute(request('policy', list(module.SUITE), automatic=True))
    assert restarted.status.run.phase == 'failed' and not restarted.suite_automatic
    assert docker.calls == []


def test_package_cutover_discards_obsolete_discovery_without_contacting_registry(prepared):
    owner, docker, module = prepared
    owner.status.components = automation_components(module)
    owner.status.checkedAt = module.now()
    owner.state['catalogSnapshot'] = {'catalog': {
        'schema': 1, 'protocol': 2, 'revision': '1' * 40,
        'images': {role: 'ghcr.io/retired/package@' + image(i)
                   for i, role in enumerate(('normal', 'hold', 'relay', 'updater'), 1)},
    }}
    owner.persist()
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert restarted.catalog is None and restarted.status.checkedAt is None
    assert all(not item.canUpdate and not item.updateAvailable
               for item in restarted.status.components if item.id in module.SUITE)
    assert docker.calls == []


def test_legacy_state_with_mediaauto_ids_and_transaction_loads_and_cleans(prepared):
    owner, docker, module = prepared
    identifier = uuid4()
    owner.state_path.write_text(json.dumps({
        'handled': [],
        'transaction': {'kind': 'mediaauto', 'verified': True, 'previous': image(1), 'hold': image(7)},
        'status': {
            'available': True,
            'components': [{
                'id': 'mediaauto', 'name': 'MediaAuto', 'currentVersion': 'v4.0.38',
                'source': 'automedia:current', 'canUpdate': True, 'updateAvailable': False, 'automatic': False,
            }],
            'run': {
                'id': str(identifier), 'phase': 'cleaning', 'services': ['mediaauto'],
                'startedAt': module.now().isoformat(),
            },
        },
    }))
    restarted = module.Controller(owner.root, owner.work, owner.media, docker=docker)
    assert [c.id for c in restarted.status.components] == ['automedia']
    assert restarted.status.run.services == ['automedia']
    batch = restarted.private / str(identifier)
    batch.mkdir()
    restarted.cleanup(batch, [image(1), image(7)])
    assert not batch.exists()
    assert ('image', 'rm', image(1)) in docker.calls
    assert ('image', 'rm', image(7)) not in docker.calls


def test_channel_mismatch_reason_is_not_overwritten_by_lower_version(prepared, monkeypatch):
    owner, docker, module = prepared
    from release_catalog import Catalog, REPOSITORY

    ROLES = ("normal", "hold", "relay", "updater")

    revision = 'a' * 40
    catalog = Catalog.parse(json.dumps({
        'schema': 1, 'protocol': 2, 'revision': revision,
        'images': {role: REPOSITORY + '@' + image(i) for i, role in enumerate(ROLES, 6)},
    }).encode())
    monkeypatch.setattr(module, 'load_catalog', lambda *a, **k: catalog)
    monkeypatch.setattr(module, 'freeze_images', lambda *a, **k: dict(zip(ROLES, [image(6), image(7), image(8), image(9)], strict=True)))
    for i in (1, 2, 3):
        docker.images[image(i)]['Config']['Labels']['org.opencontainers.image.version'] = 'v4.0.39'
    for role, idx in zip(ROLES, (6, 7, 8, 9), strict=True):
        ref = catalog.images[role]
        docker.images[ref] = {
            'Id': image(idx),
            'Config': {'Labels': {
                'org.opencontainers.image.version': f'v4.0.38-beta.{revision[:12]}',
                'org.opencontainers.image.revision': revision,
            }},
        }
    owner.state['releaseChannel'] = 'stable'
    owner.refresh(pull=True)
    suite_items = [item for item in owner.status.components if item.id in module.SUITE]
    assert all(item.reason == '套件版本与更新通道不符' and not item.canUpdate for item in suite_items)

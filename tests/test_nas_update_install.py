"""The updater migration may not modify unrelated deployment settings."""
import copy
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('nas_update_install', Path(__file__).parents[1] / 'tools/nas_update_install.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


@pytest.fixture(autouse=True)
def installer_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))


def configurations():
    def bind(source, target, readonly=False):
        return {'type': 'bind', 'source': source, 'target': target, 'read_only': readonly,
                'bind': {'create_host_path': False}}
    work = str(module.WORK)
    candidate = {'name': 'automedia', 'services': {
        'automedia': {'image': 'automedia:active', 'environment': {'AUTOMEDIA_ADMIN_PASSWORD': 'preserved'},
                      'volumes': [bind('/data', '/data'), bind(work + '/channel/status', '/run/automedia-updates/status', True),
                                  bind(work + '/channel/requests', '/run/automedia-updates/requests')]},
        'drivemby-agent': {'image': 'agent:derived', 'network_mode': 'bridge'},
        'drivemby-size-relay': {'image': 'relay:custom'},
        'pansou': {'image': module.PANSOU, 'pull_policy': 'always'},
        'update-controller': {'image': 'automedia-updater:local', 'container_name': 'automedia-update-controller',
                              'user': '1000:1001', 'network_mode': 'bridge', 'read_only': True,
                              'cap_drop': ['ALL'], 'group_add': ['994'], 'volumes': [
                                  bind('/var/run/docker.sock', '/var/run/docker.sock'),
                                  bind('/vol1/1000/Docker/automedia', '/vol1/1000/Docker/automedia'),
                                  bind(work, work), bind(work + '/registry', '/registry', True)]},
    }, 'volumes': {'pansou_data': {'external': True, 'name': 'pansou_pansou-data'}}}
    live = copy.deepcopy(candidate)
    live['services'].pop('update-controller')
    live['services']['automedia']['volumes'] = [item for item in live['services']['automedia']['volumes'] if not item['target'].startswith('/run/automedia-updates/')]
    live['services']['pansou'].update(image='automedia-pansou:previous', pull_policy='never')
    return live, candidate


def test_only_approved_topology_changes_are_accepted():
    live, candidate = configurations()
    candidate["services"]["automedia"]["environment"].update(
        AUTOMEDIA_ADMIN_USERNAME="automedia", AUTOMEDIA_BRIDGE_IP="172.17.0.1",
    )
    candidate["services"]["drivemby-size-relay"]["environment"] = {
        "DRIVEMBY_AGENT_LAN_IP": "192.168.0.4", "DRIVEMBY_AGENT_BRIDGE_IP": "172.17.0.1",
    }
    module.validate_change(live, candidate)
    assert len(live['services']) == 4


@pytest.mark.parametrize('unrelated', ['main_env', 'custom_bridge', 'relay_lan', 'agent_network', 'volume', 'socket', 'status_writable', 'broad_group', 'privileged', 'controller_mount', 'extra_service'])
def test_unrelated_or_privileged_changes_are_rejected(unrelated):
    live, candidate = configurations()
    services = candidate['services']
    if unrelated == 'main_env':
        services['automedia']['environment']['AUTOMEDIA_ADMIN_PASSWORD'] = 'changed'
    elif unrelated == 'custom_bridge':
        services['automedia']['environment']['AUTOMEDIA_BRIDGE_IP'] = '172.19.0.1'
    elif unrelated == 'relay_lan':
        services['drivemby-size-relay']['environment'] = {'DRIVEMBY_AGENT_LAN_IP': '192.168.3.4'}
    elif unrelated == 'agent_network':
        services['drivemby-agent']['network_mode'] = 'host'
    elif unrelated == 'volume':
        candidate['volumes']['pansou_data']['name'] = 'new-empty-volume'
    elif unrelated == 'socket':
        services['automedia']['volumes'].append({'type': 'bind', 'source': '/var/run/docker.sock', 'target': '/var/run/docker.sock'})
    elif unrelated == 'status_writable':
        next(item for item in services['automedia']['volumes'] if item['target'].endswith('/status'))['read_only'] = False
    elif unrelated == 'broad_group':
        services['update-controller']['group_add'].append('0')
    elif unrelated == 'privileged':
        services['update-controller']['privileged'] = True
    elif unrelated == 'controller_mount':
        services['update-controller']['volumes'].append({'type': 'bind', 'source': '/', 'target': '/host', 'bind': {'create_host_path': False}})
    else:
        services['extra'] = {'image': 'anything'}
    with pytest.raises(RuntimeError):
        module.validate_change(live, candidate)


def test_atomic_install_file_is_private_and_replaces_existing_bytes(tmp_path):
    path = tmp_path / 'environment'
    path.write_bytes(b'old')
    module.atomic_bytes(path, b'PRIVATE=new')
    assert path.read_bytes() == b'PRIVATE=new'
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]


def test_compose_normalized_false_mount_fields_may_be_omitted():
    live, candidate = configurations()
    for service in candidate['services'].values():
        for mount in service.get('volumes', []):
            mount.get('bind', {}).pop('create_host_path', None)
    # The existing mounts are also normalized by the same Compose renderer.
    for service in live['services'].values():
        for mount in service.get('volumes', []):
            mount.get('bind', {}).pop('create_host_path', None)
    module.validate_change(live, candidate)


def test_validate_change_accepts_custom_install_and_update_roots():
    live, candidate = configurations()
    custom_root = Path('/volume1/docker/automedia')
    custom_work = Path('/volume1/docker/automedia-updates')
    for mount in candidate['services']['automedia']['volumes']:
        if mount['target'] == '/run/automedia-updates/status':
            mount['source'] = str(custom_work / 'channel/status')
        elif mount['target'] == '/run/automedia-updates/requests':
            mount['source'] = str(custom_work / 'channel/requests')
    for mount in candidate['services']['update-controller']['volumes']:
        if mount['target'] == str(module.INSTALL_ROOT):
            mount['source'] = mount['target'] = str(custom_root)
        elif mount['target'] == str(module.WORK):
            mount['source'] = mount['target'] = str(custom_work)
        elif mount['target'] == '/registry':
            mount['source'] = str(custom_work / 'registry')
    module.validate_change(live, candidate, root=custom_root, work=custom_work)


def test_validate_change_accepts_custom_docker_gid_and_rejects_root_gid(monkeypatch):
    live, candidate = configurations()
    candidate['services']['update-controller']['group_add'] = ['987']
    with pytest.raises(RuntimeError):
        module.validate_change(live, candidate)
    monkeypatch.setenv('AUTOMEDIA_DOCKER_GID', '987')
    module.validate_change(live, candidate)
    candidate['services']['update-controller']['group_add'] = ['0']
    monkeypatch.setenv('AUTOMEDIA_DOCKER_GID', '0')
    with pytest.raises(RuntimeError):
        module.validate_change(live, candidate)

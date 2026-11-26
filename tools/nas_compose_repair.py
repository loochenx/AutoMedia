"""Repair Compose registration using the accepted images, never upgrade them.

After installing this release, run inside the controller: python
/controller/nas_compose_repair.py launch. The independent helper survives the
controller's replacement. Its durable plan resumes after a process/daemon crash;
errors retain the plan and every original image. No database is restored.
"""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path
import time
from uuid import UUID, uuid4

from agent_group import AGENT_NAME, RELAY_NAME, AgentGroup
from app.contracts.system_updates import ACTIVE_UPDATE_PHASES
from compose_file import atomic, digest, dump, load, regular, recover
from nas_release import Release
from system_update_controller import Controller, NAMES, atomic_json

HELPER = 'automedia-compose-repair'
LABEL = 'automedia.compose.repair'
ORDER = ('drivemby-agent', 'drivemby-size-relay', 'pansou', 'automedia', 'update-controller')


def contract(info, service):
    """Stable runtime settings; only Compose bookkeeping/instance IDs may change."""
    config, host = info['Config'], info['HostConfig']
    value = {key: config.get(key) for key in ('User', 'Entrypoint', 'WorkingDir', 'ExposedPorts', 'Healthcheck')}
    value['Entrypoint'] = config.get('Entrypoint') or []
    value['WorkingDir'] = config.get('WorkingDir') or ''
    value['ExposedPorts'] = config.get('ExposedPorts') or {}
    value['Healthcheck'] = config.get('Healthcheck') or {}
    value['Env'] = sorted(config.get('Env') or [])
    value['Cmd'] = [] if service == 'update-controller' else config.get('Cmd') or []
    value['Labels'] = {key: val for key, val in (config.get('Labels') or {}).items()
                       if not key.startswith('com.docker.compose.')}
    value['host'] = {key: host.get(key) for key in (
        'Privileged', 'ReadonlyRootfs', 'CapAdd', 'CapDrop', 'SecurityOpt', 'GroupAdd',
        'PortBindings', 'RestartPolicy', 'Memory', 'NanoCpus', 'PidsLimit', 'Tmpfs', 'Devices', 'Dns', 'ExtraHosts')}
    # Docker/Compose versions and daemon restoration can encode an unset list
    # as null or [], and capabilities with or without the CAP_ prefix. Compare
    # their actual meaning, without ignoring any permissions or limits.
    for key in ('CapAdd', 'CapDrop'):
        value['host'][key] = sorted(str(cap).upper().removeprefix('CAP_') for cap in host.get(key) or [])
    value['host']['GroupAdd'] = sorted(host.get('GroupAdd') or [])
    for key in ('Devices', 'Dns', 'ExtraHosts'):
        value['host'][key] = host.get(key) or []
    for key in ('PortBindings', 'Tmpfs'):
        value['host'][key] = host.get(key) or {}
    value['host']['SecurityOpt'] = sorted('no-new-privileges' if item in {
        'no-new-privileges', 'no-new-privileges:true', 'no-new-privileges=true'} else item
        for item in host.get('SecurityOpt') or [])
    value['network'] = 'agent' if service == 'drivemby-size-relay' else host.get('NetworkMode')
    value['mounts'] = sorted((m['Type'], m['Source'], m['Destination'], m['RW']) for m in info['Mounts'])
    return json.loads(json.dumps(value))


class Repair:
    def __init__(self, owner, identifier):
        self.owner = owner
        self.batch = owner.private / ('compose-repair-' + str(UUID(identifier)))
        self.path = self.batch / 'repair.json'
        self.plan = None

    def save(self):
        atomic_json(self.path, self.plan)

    def render(self):
        owner = self.owner
        return json.loads(owner.docker.call('compose', '--project-name', 'automedia',
            '--project-directory', owner.root, '--env-file', owner.root / '.env',
            '-f', owner.root / 'docker-compose.yml', 'config', '--format', 'json',
            capture=True, max_bytes=2 * 1024 * 1024))

    def prepare(self):
        owner = self.owner
        state = json.loads(regular(owner.state_path))
        run = state.get('status', {}).get('run') or {}
        if (state.get('transaction') or run.get('phase') in ACTIVE_UPDATE_PHASES
                or (owner.channel / 'requests/request.json').exists()):
            raise RuntimeError('compose_repair_update_pending')
        release = object.__new__(Release)
        release.root = owner.root
        release.require_idle()
        current = {service: owner.docker.inspect(name) for service, name in NAMES.items()}
        if not all(info['State']['Running'] for info in current.values()):
            raise RuntimeError('compose_repair_requires_running_services')
        # Do not convert the live file while an old reader is still installed.
        owner.docker.call('exec', NAMES['update-controller'], 'python', '-c', 'import compose_file')
        raw = regular(owner.root / 'docker-compose.yml')
        config = load(raw)
        if set(config['services']) != set(NAMES):
            raise RuntimeError('compose_repair_topology_invalid')
        yaml = dump(config)
        if self.batch.is_symlink():
            raise RuntimeError('compose_repair_journal_unsafe')
        # Before repair.json is durable no live file or container is changed.
        # A crash during preparation can safely rebuild this private snapshot.
        self.batch.mkdir(mode=0o700, exist_ok=True)
        atomic(self.batch / 'before', raw)
        atomic(self.batch / 'yaml', yaml)
        self.plan = {'schema': 1, 'phase': 'prepared', 'before': digest(raw), 'yaml': digest(yaml),
            'environment': digest(regular(owner.root / '.env')), 'render': self.render(), 'done': [],
            'images': {s: i['Image'] for s, i in current.items()},
            'contracts': {s: contract(i, s) for s, i in current.items()},
            'identity': AgentGroup(owner.docker, lambda *_: None).identity(),
            'signingKey': digest(regular(owner.root / 'data/strm-sign.key'))}
        self.save()

    def validate(self):
        owner = self.owner
        if (self.plan.get('schema') != 1 or set(self.plan['images']) != set(NAMES)
                or self.plan['before'] != digest(regular(self.batch / 'before'))
                or self.plan['yaml'] != digest(regular(self.batch / 'yaml'))
                or self.plan['environment'] != digest(regular(owner.root / '.env'))
                or regular(owner.root / 'docker-compose.yml') not in (
                    regular(self.batch / 'before'), regular(self.batch / 'yaml'))):
            raise RuntimeError('compose_repair_inputs_changed')
        for image in self.plan['images'].values():
            if owner.docker.image(image)['Id'] != image:
                raise RuntimeError('compose_repair_image_missing')
        if digest(regular(owner.root / 'data/strm-sign.key')) != self.plan['signingKey']:
            raise RuntimeError('compose_repair_signing_key_changed')

    def run(self):
        owner = self.owner
        if self.batch.is_symlink():
            raise RuntimeError('compose_repair_journal_unsafe')
        # Lock ordering matches request admission (repair fence then release).
        with (owner.root / '.compose-repair.lock').open('a') as fence:
            fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with owner.exclusive():
                recover(owner.root)
                if self.path.exists():
                    self.plan = json.loads(regular(self.path))
                else:
                    self.prepare()
                self.validate()
                if self.plan['phase'] == 'verified':
                    return self.plan
                # A restarted driver may find its replacement already running.
                # It is fenced from requests and is safe to stop again.
                owner.docker.compose('stop', 'update-controller', 'automedia')
                atomic(owner.root / 'docker-compose.yml', regular(self.batch / 'yaml'))
                if self.render() != self.plan['render']:
                    atomic(owner.root / 'docker-compose.yml', regular(self.batch / 'before'))
                    owner.docker.compose('start', 'automedia', 'update-controller')
                    raise RuntimeError('compose_repair_yaml_semantics_changed')
                self.plan['phase'] = 'recreating'
                self.save()
                if 'drivemby-size-relay' not in self.plan['done']:
                    owner.docker.compose('stop', 'drivemby-size-relay', 'drivemby-agent')
                override = self.batch / 'images.json'
                atomic_json(override, {'services': {service: {
                    'image': image, 'pull_policy': 'never', **({'command': []} if service == 'update-controller' else {})
                } for service, image in self.plan['images'].items()}})
                for service in ORDER:
                    if service in self.plan['done']:
                        owner.docker.compose('start', service)
                        continue
                    owner.docker.compose('up', '-d', '--no-build', '--no-deps', '--force-recreate',
                                         '--pull', 'never', service, override=override)
                    self.verify_container(service)
                    self.plan['done'].append(service)
                    self.save()
                AgentGroup(owner.docker, lambda *_: None).ready(self.plan['identity'])
                for service in ('automedia', 'pansou', 'update-controller'):
                    owner.docker.ready(NAMES[service])
                for service in ORDER:
                    self.verify_container(service)
                relay = owner.docker.inspect(RELAY_NAME)
                if relay['HostConfig']['NetworkMode'] != 'container:' + owner.docker.inspect(AGENT_NAME)['Id']:
                    raise RuntimeError('compose_repair_agent_namespace_mismatch')
                self.validate()
                self.plan['phase'] = 'verified'
                self.save()
        # A crash here resumes at the verified checkpoint, never replays work.
        return self.plan

    def verify_container(self, service):
        info = self.owner.docker.inspect(NAMES[service])
        expected, actual = self.plan['contracts'][service], contract(info, service)
        fields = [key for key in expected if expected[key] != actual[key] and key != 'host']
        fields += ['host.' + key for key in expected['host'] if expected['host'][key] != actual['host'][key]]
        if info['Image'] != self.plan['images'][service]:
            fields.append('image')
        if info['Config']['Labels'].get('com.docker.compose.project.config_files') != str(self.owner.root / 'docker-compose.yml'):
            fields.append('composeFiles')
        if fields:
            # Only field names, never env values, credentials or mount contents.
            atomic_json(self.batch / 'failure.json', {'service': service, 'fields': fields})
            raise RuntimeError('compose_repair_runtime_contract_changed:' + service + ':' + ','.join(fields))


def launch(owner):
    """Delegate using the same hardened mounts/permissions as suite handover."""
    from suite_update import executor_arguments
    identifier = str(uuid4())
    image = owner.docker.inspect(NAMES['update-controller'])['Image']
    arguments = executor_arguments(owner, HELPER, LABEL + '=' + identifier)
    arguments += ['--entrypoint', 'python', image, '/controller/nas_compose_repair.py', 'execute',
        '--id', identifier, '--root', str(owner.root), '--work', str(owner.work), '--media', str(owner.media)]
    owner.docker.call(*arguments)
    return {'id': identifier, 'helper': HELPER}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['launch', 'execute'])
    parser.add_argument('--id')
    parser.add_argument('--root', type=Path, default=Path('/vol1/1000/Docker/automedia'))
    parser.add_argument('--work', type=Path, default=Path('/vol1/1000/Docker/automedia-updates'))
    parser.add_argument('--media', type=Path, default=Path('/vol1/1000/Media'))
    args = parser.parse_args()
    owner = Controller(args.root, args.work, args.media)
    if args.operation == 'launch':
        print(json.dumps(launch(owner)))
        return
    current = owner.docker.inspect(HELPER)
    if (current['Config'].get('Labels') or {}).get(LABEL) != str(UUID(args.id)):
        raise RuntimeError('compose_repair_helper_owner_invalid')
    # Docker only arms restart monitoring after a successful initial start.
    time.sleep(10)
    repair = Repair(owner, args.id)
    result = repair.run()
    owner.docker.call('update', '--restart=no', HELPER)
    print(json.dumps({'phase': result['phase'], 'id': args.id, 'singleFile': True}))


if __name__ == '__main__':
    main()

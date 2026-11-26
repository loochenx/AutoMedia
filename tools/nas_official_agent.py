"""Migrate only the Agent/relay group to the official Agent image.

Run inside the dedicated updater image with its project/work mounts and read-only
mounts for external env_file inputs referenced by the trusted template.
The old topology and Agent volume stay recoverable until acceptance succeeds.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
from pathlib import Path
from uuid import uuid4

from agent_group import AGENT_IMAGE, AGENT_NAME, RELAY_NAME, AgentGroup
from nas_update_install import atomic_bytes, normalized
from system_update_controller import Controller


def validate_change(live: dict, candidate: dict, relay_image: str) -> None:
    if set(live['services']) != set(candidate['services']) or len(live['services']) != 5:
        raise RuntimeError('official_agent_requires_existing_five_service_project')
    expected = copy.deepcopy(live)
    candidate = copy.deepcopy(candidate)
    agent = expected['services']['drivemby-agent']
    agent.update(image=AGENT_IMAGE, pull_policy='always', cap_add=['DAC_OVERRIDE'])
    relay = expected['services']['drivemby-size-relay']
    relay.update(image=relay_image, cap_add=['NET_ADMIN', 'SETPCAP', 'DAC_OVERRIDE'])
    for value in (expected, candidate):
        for service in value['services'].values():
            if service.get('cap_add'):
                service['cap_add'] = sorted(service['cap_add'])
    if normalized(expected) != normalized(candidate):
        raise RuntimeError('unrelated_configuration_changed')


def migrate(owner: Controller, template: Path, relay_image: str) -> Path:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]*', relay_image):
        raise ValueError('invalid_relay_image')
    batch = owner.private / ('official-agent-' + str(uuid4()))
    batch.mkdir(mode=0o700)
    group = AgentGroup(owner.docker, lambda phase, message: None)
    with owner.exclusive():
        if owner.state.get('transaction') or (owner.channel / 'requests/request.json').exists():
            raise RuntimeError('an_update_is_pending')
        # Do not rewrite the daemon's request journal while its owner runs.
        owner.docker.call('pull', AGENT_IMAGE)
        candidate_id = owner.docker.image(AGENT_IMAGE)['Id']
        relay_id = owner.docker.image(relay_image)['Id']
        if owner.docker.image(relay_id)['Config']['Entrypoint'][:1] != ['/usr/local/sbin/automedia-relay-init.sh']:
            raise RuntimeError('relay_network_initializer_missing')
        baseline = {name: (owner.root / name).read_bytes() for name in ('.env', 'docker-compose.yml')}
        for name, content in baseline.items():
            atomic_bytes(batch / name, content)
        current = owner.docker.inspect(AGENT_NAME)
        previous, old_relay = current['Image'], owner.docker.inspect(RELAY_NAME)['Image']
        expected = group.identity()
        (batch / 'agent-data').mkdir()
        owner.docker.call('cp', AGENT_NAME + ':/data/.', batch / 'agent-data')
        group.probe(candidate_id, batch, expected)
        environment = baseline['.env'].decode()
        environment = re.sub(r'(?m)^\s*(?:export\s+)?DRIVEMBY_(?:AGENT|SIZE_RELAY)_IMAGE\s*=.*\n?', '', environment)
        environment = environment.rstrip() + '\nDRIVEMBY_SIZE_RELAY_IMAGE=' + relay_image + '\n'
        atomic_bytes(batch / 'candidate.env', environment.encode())
        command = ['compose', '--project-name', 'automedia', '--project-directory', str(owner.root),
                   '--env-file', str(batch / 'candidate.env'), '-f', str(template), 'config', '--format', 'json']
        candidate = json.loads(owner.docker.call(*command, capture=True))
        live = json.loads(owner.docker.call('compose', '--project-name', 'automedia', '--project-directory', str(owner.root),
                         '--env-file', str(owner.root / '.env'), '-f', str(owner.root / 'docker-compose.yml'),
                         'config', '--format', 'json', capture=True))
        validate_change(live, candidate, relay_image)
        # The helper's phase callback would change the daemon journal: just run
        # the same read-only safety check under the shared release lock here.
        from nas_release import Release
        check = object.__new__(Release)
        check.root = owner.root
        check.require_idle()
        owner.docker.call('image', 'save', '-o', batch / 'recovery-images.tar', previous, old_relay)
        atomic_bytes(batch / 'state.json', json.dumps({'phase': 'prepared', 'agent': previous, 'relay': old_relay,
                                                     'identity': expected}).encode())
        try:
            atomic_bytes(owner.root / '.env', environment.encode())
            from compose_file import dump
            atomic_bytes(owner.root / 'docker-compose.yml', dump(candidate))
            group.switch(candidate_id, relay_id, expected, batch / 'candidate.json')
            if group.identity() != expected:
                raise RuntimeError('agent_identity_changed')
            atomic_bytes(batch / 'state.json', json.dumps({'phase': 'verified', 'identity': expected,
                                                         'official_image': candidate_id, 'relay_image': relay_id}).encode())
        except BaseException:
            for name, content in baseline.items():
                atomic_bytes(owner.root / name, content)
            group.switch(previous, old_relay, expected, batch / 'recovery.json')
            raise
    return batch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/vol1/1000/Docker/automedia'))
    parser.add_argument('--work', type=Path, default=Path('/vol1/1000/Docker/automedia-updates'))
    parser.add_argument('--template', type=Path, required=True)
    parser.add_argument('--relay-image', required=True)
    args = parser.parse_args()
    owner = Controller(args.root, args.work, Path('/vol1/1000/Media'))
    print(json.dumps({'official_agent_migrated': True, 'batch': str(migrate(owner, args.template, args.relay_image))}))


if __name__ == '__main__':
    main()

"""One-time v1 -> v2 bootstrap, using only CI-published images and original data."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
from uuid import uuid4

from app.contracts.system_updates import UpdateRun
from nas_update_install import atomic_bytes
from release_bundle import unpack
from release_catalog import ROLE_SERVICE, SUITE, freeze_images, load_catalog
from suite_update import CONTROLLER, SuiteUpdate
from system_update_controller import Controller, now
from compose_file import load, dump


def normalized_environment(raw: bytes):
    text = raw.decode()
    for name in ('AUTOMEDIA_UPDATER_IMAGE', 'DRIVEMBY_SIZE_RELAY_IMAGE'):
        text = re.sub(r'(?m)^\s*(?:export\s+)?' + name + r'\s*=.*\n?', '', text)
    return (text.rstrip() + '\nAUTOMEDIA_UPDATER_IMAGE=automedia-updater:current\nDRIVEMBY_SIZE_RELAY_IMAGE=automedia-relay:current\n').encode()


def bootstrap(owner):
    owner.catalog = load_catalog(owner.docker, pull=True)
    if not set(ROLE_SERVICE) <= set(owner.catalog.images):
        raise RuntimeError("suite_catalog_requires_nas_topology_migration")
    images = freeze_images(owner.docker, owner.catalog)
    if owner.docker.inspect('automedia')['Image'] != images['normal']:
        raise RuntimeError('deploy_the_v1_v2_compatible_main_image_first')
    identifier = uuid4()
    owner.status.run = UpdateRun(id=identifier, phase='validating', services=list(SUITE), startedAt=now())
    suite = SuiteUpdate(owner)
    with owner.exclusive():
        state = json.loads(owner.state_path.read_bytes())
        if state.get('transaction') or (owner.channel / 'requests/request.json').exists():
            raise RuntimeError('an_update_is_pending')
        if json.loads((owner.channel / 'status/current.json').read_bytes())['protocol'] != 1:
            raise RuntimeError('bootstrap_requires_legacy_protocol_1')
        suite.batch.mkdir(mode=0o700)
        # Root Compose is already resolved private JSON. Change just two image
        # aliases, without re-reading external private env_file inputs.
        baseline = {name: (owner.root / name).read_bytes() for name in ('.env', 'docker-compose.yml')}
        config = load(baseline['docker-compose.yml'])
        if set(config['services']) != {'automedia', 'drivemby-agent', 'drivemby-size-relay', 'pansou', 'update-controller'}:
            raise RuntimeError('bootstrap_topology_invalid')
        source = suite.batch / 'bootstrap-source'
        owner.docker.call('cp', 'automedia:/opt/automedia/release.tar.gz', suite.batch / 'release.tar.gz')
        unpack(suite.batch / 'release.tar.gz', source)
        template = owner.root / 'deploy/automedia-runtime.compose.yml'
        if template.exists():
            shutil.copy2(template, suite.batch / 'legacy-template.yml')
        for name, content in baseline.items():
            atomic_bytes(suite.batch / ('legacy-' + name), content)
        owner.docker.compose('stop', 'update-controller')
        shutil.copy2(owner.state_path, suite.batch / 'legacy-state.json')
        try:
            owner.state = json.loads(owner.state_path.read_bytes())
            config['services']['drivemby-size-relay']['image'] = 'automedia-relay:current'
            config['services']['update-controller']['image'] = 'automedia-updater:current'
            for service, alias in [('drivemby-size-relay', 'automedia-relay:current'), ('update-controller', 'automedia-updater:current')]:
                container = 'automedia-drivemby-size-relay' if service.startswith('drivemby') else CONTROLLER
                owner.docker.call('tag', owner.docker.inspect(container)['Image'], alias)
            atomic_bytes(owner.root / '.env', normalized_environment(baseline['.env']))
            atomic_bytes(owner.root / 'docker-compose.yml', dump(config))
            atomic_bytes(template, (source / 'deploy/automedia-runtime.compose.yml').read_bytes())
            suite.prepare(list(SUITE), bootstrap=True)
            suite.plan['legacyProtocol'] = 1
            suite.save()
            suite.launch_executor()
            suite.wait_executor()
            # Only the executor writes after this lock is released.
            owner.passive.set()
        except Exception:
            if suite.plan:
                suite.remove_executor()
            for name, raw in baseline.items():
                atomic_bytes(owner.root / name, raw)
            atomic_bytes(owner.state_path, (suite.batch / 'legacy-state.json').read_bytes())
            if (suite.batch / 'legacy-template.yml').exists():
                atomic_bytes(template, (suite.batch / 'legacy-template.yml').read_bytes())
            owner.docker.compose('start', 'update-controller')
            raise
    return {'requestId': str(identifier), 'targetVersion': owner.catalog.revision}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/vol1/1000/Docker/automedia'))
    parser.add_argument('--work', type=Path, default=Path('/vol1/1000/Docker/automedia-updates'))
    parser.add_argument('--media', type=Path, default=Path('/vol1/1000/Media'))
    args = parser.parse_args()
    print(json.dumps(bootstrap(Controller(args.root, args.work, args.media))))


if __name__ == '__main__':
    main()

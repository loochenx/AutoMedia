"""Add the approved updater to an existing four-service deployment.

This only changes PanSou's official image policy and adds bounded IPC mounts.
Application code must already have passed the normal code-release gate.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4

INSTALL_ROOT = Path(os.environ.get('AUTOMEDIA_INSTALL_ROOT', '/vol1/1000/Docker/automedia'))
WORK = Path(os.environ.get('AUTOMEDIA_UPDATE_ROOT', '/vol1/1000/Docker/automedia-updates'))
PANSOU = 'ghcr.io/fish2018/pansou-web:latest'
SERVICES = {'automedia', 'drivemby-agent', 'drivemby-size-relay', 'pansou'}


def normalized(config):
    value = copy.deepcopy(config)
    for service in value['services'].values():
        if 'volumes' in service:
            service['volumes'].sort(key=lambda mount: mount['target'])
    return value


def validate_change(live, candidate, *, root: Path | None = None, work: Path | None = None, docker_gid: str | None = None):
    from nas_compose_guard import effective_config

    install_root = Path(root) if root is not None else INSTALL_ROOT
    update_root = Path(work) if work is not None else WORK
    expected_gid = (docker_gid if docker_gid is not None else (os.environ.get('AUTOMEDIA_DOCKER_GID') or '994')).strip()
    if not expected_gid.isdigit() or expected_gid == '0':
        raise RuntimeError('Update controller privileges differ')
    if set(live['services']) != SERVICES or set(candidate['services']) != SERVICES | {'update-controller'}:
        raise RuntimeError('Installation requires the existing four-service project')
    expected = copy.deepcopy(live)
    expected['services']['pansou']['image'] = PANSOU
    expected['services']['pansou']['pull_policy'] = 'always'
    mounts = [mount for mount in candidate['services']['automedia']['volumes']
              if mount['target'] in {'/run/automedia-updates/status', '/run/automedia-updates/requests'}]
    required = {
        '/run/automedia-updates/status': ('status', True),
        '/run/automedia-updates/requests': ('requests', False),
    }
    if len(mounts) != 2:
        raise RuntimeError('Update communication mounts are incomplete')
    for mount in mounts:
        name, readonly = required[mount['target']]
        if (mount.get('type') != 'bind' or mount.get('source') != str(update_root / 'channel' / name)
                or bool(mount.get('read_only')) != readonly or mount.get('bind', {}).get('create_host_path', False) is not False):
            raise RuntimeError('Update communication permissions differ')
    expected['services']['automedia']['volumes'].extend(mounts)
    controller = candidate['services']['update-controller']
    if (controller.get('container_name') != 'automedia-update-controller'
            or controller.get('user') != '1000:1001' or controller.get('network_mode') != 'bridge'
            or not controller.get('read_only') or controller.get('privileged')
            or set(controller.get('cap_drop', [])) != {'ALL'} or controller.get('cap_add')
            or controller.get('ports') or set(controller.get('group_add', [])) != {expected_gid}):
        raise RuntimeError('Update controller privileges differ')
    required_mounts = {'/var/run/docker.sock': ('/var/run/docker.sock', False),
                       str(install_root): (str(install_root), False),
                       str(update_root): (str(update_root), False), '/registry': (str(update_root / 'registry'), True)}
    actual = {mount['target']: (mount.get('source'), bool(mount.get('read_only')))
              for mount in controller.get('volumes', []) if mount.get('type') == 'bind'
              and mount.get('bind', {}).get('create_host_path', False) is False}
    if actual != required_mounts or len(controller.get('volumes', [])) != len(required_mounts):
        raise RuntimeError('Update controller mounts differ')
    if any(mount.get('source') == '/var/run/docker.sock' for key, service in candidate['services'].items()
           if key != 'update-controller' for mount in service.get('volumes', [])):
        raise RuntimeError('A business service must not hold the Docker socket')
    expected['services']['update-controller'] = controller
    if effective_config(normalized(expected)) != effective_config(normalized(candidate)):
        raise RuntimeError('Unrelated runtime configuration changed; installation refused')


def atomic_bytes(path, content):
    temporary = path.with_name(f'.{uuid4()}.tmp')
    try:
        with temporary.open('xb') as stream:
            os.chmod(temporary, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


class Installation:
    def __init__(self, root, template):
        self.root, self.template = root.resolve(strict=True), template.resolve(strict=True)
        self.batch = WORK / 'private' / ('install-' + str(uuid4()))

    @contextmanager
    def exclusive(self):
        with (self.root / '.release.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def command(self, *args, capture=False):
        with (self.batch / 'install.log').open('ab') as log:
            return subprocess.run(list(map(str, args)), check=True, stdout=subprocess.PIPE if capture else log,
                                  stderr=log).stdout

    def render(self, template, env):
        return json.loads(self.command('docker', 'compose', '--project-name', 'automedia',
            '--project-directory', self.root, '--env-file', env, '-f', template,
            'config', '--format', 'json', capture=True))

    def compose(self, *args):
        self.command('docker', 'compose', '--project-name', 'automedia', '--project-directory', self.root,
                     '--env-file', self.root / '.env', '-f', self.root / 'docker-compose.yml', *args)

    def healthy(self, name):
        for _ in range(90):
            state = json.loads(self.command('docker', 'inspect', name, capture=True))[0]['State']
            if state.get('Running') and state.get('Health', {}).get('Status') == 'healthy':
                return
            time.sleep(2)
        raise RuntimeError('Service not healthy after updater installation')

    def apply(self):
        if os.getuid() != 1000 or os.getgid() != 1001:
            raise RuntimeError('Run as the existing NAS deployment user 1000:1001')
        WORK.mkdir(mode=0o700, exist_ok=True)
        for folder, mode in ((WORK / 'private', 0o700), (WORK / 'channel', 0o755),
                             (WORK / 'channel/status', 0o755), (WORK / 'channel/requests', 0o700),
                             (WORK / 'registry', 0o700)):
            if folder.is_symlink():
                raise RuntimeError('Update directory cannot be a symbolic link')
            folder.mkdir(mode=mode, exist_ok=True)
            folder.chmod(mode)
        self.batch.mkdir(mode=0o700)
        with self.exclusive():
            raw = {name: (self.root / name).read_bytes() for name in ('docker-compose.yml', '.env')}
            live = self.render(self.root / 'docker-compose.yml', self.root / '.env')
            alias = live['services']['automedia']['image']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]*', alias):
                raise RuntimeError('Current AutoMedia image is not an updateable alias')
            text = raw['.env'].decode()
            text = re.sub(r'(?m)^\s*(?:export\s+)?AUTOMEDIA_IMAGE\s*=.*\n?', '', text)
            environment = (text.rstrip() + '\nAUTOMEDIA_IMAGE=' + alias + '\n').encode()
            atomic_bytes(self.batch / 'candidate.env', environment)
            candidate = self.render(self.template, self.batch / 'candidate.env')
            gid_match = re.findall(r'(?m)^\s*(?:export\s+)?AUTOMEDIA_DOCKER_GID\s*=\s*["\']?([^"\'\s#]+)', text)
            docker_gid = os.environ.get('AUTOMEDIA_DOCKER_GID') or (gid_match[-1] if gid_match else '994')
            validate_change(live, candidate, root=self.root, work=WORK, docker_gid=docker_gid)
            image = candidate['services']['update-controller']['image']
            self.command('docker', 'image', 'inspect', image, capture=True)
            state = {'phase': 'prepared', 'compose_sha256': hashlib.sha256(raw['docker-compose.yml']).hexdigest()}
            atomic_bytes(self.batch / 'state.json', json.dumps(state).encode())
            for name, content in raw.items():
                atomic_bytes(self.batch / name, content)
            try:
                atomic_bytes(self.root / '.env', environment)
                atomic_bytes(self.root / 'docker-compose.yml', json.dumps(candidate, ensure_ascii=False).encode())
                self.compose('up', '-d', '--no-build', '--no-deps', '--pull', 'never', 'automedia')
                self.healthy('automedia')
                self.compose('up', '-d', '--no-build', '--no-deps', '--pull', 'never', 'update-controller')
                self.healthy('automedia-update-controller')
                # PanSou is first recreated by the update controller after its own
                # cold backup and health gate, not by this topology operation.
                atomic_bytes(self.batch / 'state.json', json.dumps({**state, 'phase': 'installed'}).encode())
            except BaseException:
                try:
                    self.compose('stop', 'update-controller')
                    self.compose('rm', '-f', 'update-controller')
                finally:
                    for name, content in raw.items():
                        atomic_bytes(self.root / name, content)
                    self.compose('up', '-d', '--no-build', '--no-deps', '--pull', 'never', 'automedia')
                    self.healthy('automedia')
                raise
        return str(self.batch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--template', type=Path, required=True)
    args = parser.parse_args()
    batch = Installation(args.root, args.template).apply()
    print(json.dumps({'installed': True, 'batch': batch}))


if __name__ == '__main__':
    main()

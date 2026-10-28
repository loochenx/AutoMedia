"""Read the official Agent's version without binding a candidate to the cloud."""
from __future__ import annotations

import json
import subprocess
from typing import Protocol
from uuid import uuid4

from app.version import version_label
from agent_group import AGENT_NAME, validate_official_image


class VersionDocker(Protocol):
    def call(self, *args, capture=False, timeout=1800, max_bytes=None): ...
    def inspect(self, name): ...
    def image(self, name): ...


class OfficialVersions:
    def __init__(self, docker: VersionDocker, state: dict):
        self.docker, self.state = docker, state

    def session(self, container: str) -> str | None:
        raw = self.docker.call(
            'exec', container, '/usr/bin/wget', '-T', '3', '-q', '-O', '-',
            'http://127.0.0.1:8097/ui/api/session', capture=True, timeout=8, max_bytes=4096,
        )
        data = json.loads(raw)
        return version_label(data.get('version')) if isinstance(data, dict) else None

    def agent(self, metadata: dict, *, running: bool, probe: bool = True) -> str | None:
        image = metadata['Id']
        cache = self.state.setdefault('officialVersionCache', {})
        if not isinstance(cache, dict):
            cache = self.state['officialVersionCache'] = {}
        if version := version_label(cache.get(image)):
            return version
        if not running and not probe:
            return None
        try:
            version = self.running(image) if running else self.candidate(image, metadata)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, RuntimeError):
            return None  # Version lookup cannot turn a successful digest check into failure.
        if version:
            cache[image] = version
            self.state['officialVersionCache'] = dict(list(cache.items())[-16:])
        return version

    def running(self, image: str) -> str | None:
        before = self.docker.inspect(AGENT_NAME)
        if before['Image'] != image or not before.get('State', {}).get('Running'):
            return None
        version = self.session(AGENT_NAME)
        after = self.docker.inspect(AGENT_NAME)
        if (after['Image'], after.get('Id')) != (image, before.get('Id')):
            return None
        return version

    def candidate(self, image: str, metadata: dict) -> str | None:
        validate_official_image(metadata)
        token = uuid4().hex
        name = 'mediaauto-agent-version-' + token
        label = 'mediaauto.agent.version_probe'
        # The container exits and removes itself even if its caller disappears.
        # No identity, media volume, host port or cloud connection is involved.
        command = '''
/usr/local/bin/drivemby-agent >/tmp/agent.log 2>&1 &
agent_pid=$!
trap 'kill -KILL "$agent_pid" 2>/dev/null || true; wait "$agent_pid" 2>/dev/null || true' EXIT
attempt=0
while [ "$attempt" -lt 20 ]; do
    if /usr/bin/wget -T 1 -q -O /tmp/session.json http://127.0.0.1:8097/ui/api/session; then
        cat /tmp/session.json
        exit 0
    fi
    attempt=$((attempt + 1))
    sleep .2
done
exit 1
'''
        completed = False
        try:
            raw = self.docker.call(
                'run', '--rm', '--name', name, '--label', label + '=' + token,
                '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true', '--user', '1000:1001',
                '--memory', '64m', '--cpus', '0.25', '--pids-limit', '32',
                '--tmpfs', '/data:size=1m,uid=1000,gid=1001,mode=0700',
                '--tmpfs', '/tmp:size=8m,mode=1777',
                '-e', 'DRIVEMBY_URL=http://127.0.0.1:8099',
                '--entrypoint', '/bin/sh', image, '-c', command,
                capture=True, max_bytes=4096, timeout=40,
            )
            completed = True
            data = json.loads(raw)
            return version_label(data.get('version')) if isinstance(data, dict) else None
        finally:
            if not completed:
                try:
                    probe = self.docker.inspect(name)
                except (OSError, subprocess.SubprocessError, KeyError):
                    probe = None
                if probe and (probe['Config'].get('Labels') or {}).get(label) == token:
                    self.docker.call('rm', '-f', name, timeout=20)

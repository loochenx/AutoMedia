"""Official Agent plus the project's relay, managed as one network group.

Only fixed images and paths are accepted. Candidate probes use cloned identity
files and --network none, never the live Agent volume or cloud registration.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Callable, Protocol

AGENT_IMAGE = 'registry.cn-hangzhou.aliyuncs.com/inch-studio/drivemby-agent:latest'
AGENT_NAME = 'automedia-drivemby-agent'
RELAY_NAME = 'automedia-drivemby-size-relay'
RELAY_ENTRYPOINT = '/usr/local/sbin/automedia-relay-init.sh'


class AgentDocker(Protocol):
    def call(self, *args, capture=False, timeout=1800): ...
    def inspect(self, name): ...
    def image(self, name): ...
    def compose(self, *args, override: Path | None = None): ...
    def ready(self, container, *, seconds=180): ...


def identity_digest(raw: bytes) -> str:
    if len(raw) > 65536:
        raise ValueError('agent_identity_oversize')
    value = json.loads(raw)
    if not isinstance(value, dict) or not value.get('agentId') or not value.get('token') or value.get('driveAccountId') is None:
        raise ValueError('agent_identity_missing')
    payload = [str(value['agentId']), str(value['driveAccountId']), str(value['token'])]
    return hashlib.sha256(json.dumps(payload, separators=(',', ':')).encode()).hexdigest()


def official_layout(docker: AgentDocker) -> bool:
    agent, relay = docker.inspect(AGENT_NAME), docker.inspect(RELAY_NAME)
    entry = agent['Config'].get('Entrypoint') or []
    relay_entry = relay['Config'].get('Entrypoint') or []
    caps = {str(cap).removeprefix('CAP_') for cap in agent.get('HostConfig', {}).get('CapAdd') or []}
    return (entry == ['/usr/local/bin/drivemby-agent'] and relay_entry[:1] == [RELAY_ENTRYPOINT]
            and caps == {'DAC_OVERRIDE'} and agent.get('HostConfig', {}).get('NetworkMode') == 'bridge')


def validate_official_image(metadata: dict) -> None:
    config = metadata['Config']
    if (config.get('Entrypoint') != ['/usr/local/bin/drivemby-agent']
            or config.get('Cmd') or '/data' not in (config.get('Volumes') or {})
            or metadata.get('Os', 'linux') != 'linux'
            or metadata.get('Architecture', 'amd64') != 'amd64'):
        raise RuntimeError('official_agent_contract_changed')


class AgentGroup:
    def __init__(self, docker: AgentDocker, phase: Callable[[str, str], None]):
        self.docker, self.phase = docker, phase

    def identity(self, container=AGENT_NAME) -> str:
        return identity_digest(self.docker.call('exec', container, 'cat', '/data/agent.json', capture=True))

    def probe_name(self, batch: Path) -> str:
        return 'automedia-agent-probe-' + hashlib.sha256(str(batch).encode()).hexdigest()[:16]

    def cleanup_probe(self, batch: Path) -> None:
        name = self.probe_name(batch)
        try:
            metadata = self.docker.inspect(name)
        except (OSError, subprocess.CalledProcessError):
            return
        if (metadata['Config'].get('Labels') or {}).get('automedia.agent.batch') != str(batch):
            raise RuntimeError('agent_probe_owner_mismatch')
        self.docker.call('rm', '-f', name)

    def _http(self, namespace: str) -> None:
        helper = self.docker.inspect('automedia')['Image']
        code = ('import json,urllib.request;'
                'r=urllib.request.urlopen("http://127.0.0.1:8097/ui/api/session",timeout=3);'
                'assert r.status==200 and isinstance(json.load(r),dict)')
        self.docker.call('run', '--rm', '--network', 'container:' + namespace,
                         '--read-only', '--cap-drop', 'ALL', '--tmpfs', '/tmp:size=8m',
                         '--tmpfs', '/data:size=1m', '--entrypoint', 'python', helper, '-c', code,
                         timeout=15)

    def wait_agent(self, container=AGENT_NAME) -> None:
        for _ in range(30):
            try:
                self._http(container)
                return
            except (OSError, subprocess.SubprocessError):
                time.sleep(2)
        raise RuntimeError('official_agent_not_ready')

    def probe(self, candidate: str, batch: Path, expected: str) -> None:
        validate_official_image(self.docker.image(candidate))
        name = self.probe_name(batch)
        data = batch / 'probe-data'
        shutil.copytree(batch / 'agent-data', data, symlinks=True)
        created = False
        try:
            self.docker.call('run', '-d', '--name', name, '--label', 'automedia.agent.batch=' + str(batch),
                             '--network', 'none', '--cap-drop', 'ALL', '--cap-add', 'DAC_OVERRIDE',
                             '--security-opt', 'no-new-privileges:true', '--tmpfs', '/tmp:size=8m',
                             '-v', str(data) + ':/data', '-e', 'DRIVEMBY_URL=http://127.0.0.1:8099', candidate)
            created = True
            self.wait_agent(name)
            if self.identity(name) != expected:
                raise RuntimeError('candidate_changed_agent_identity')
        finally:
            if created:
                self.cleanup_probe(batch)

    def ready(self, expected: str) -> None:
        self.wait_agent()
        if self.identity() != expected:
            raise RuntimeError('agent_identity_changed')
        # The initializer drops network capabilities before the relay serves.
        # Inspect runtime privileges only after that initialization completes.
        self.docker.ready(RELAY_NAME)
        for container in (AGENT_NAME, RELAY_NAME):
            raw = self.docker.call('exec', container, 'cat', '/proc/1/status', capture=True).decode()
            fields = dict(line.split(':', 1) for line in raw.splitlines() if ':' in line)
            if (any(fields.get(key, '').strip() != '0000000000000002' for key in ('CapEff', 'CapPrm', 'CapBnd'))
                    or fields.get('NoNewPrivs', '').strip() != '1'):
                raise RuntimeError('agent_group_capabilities_not_reduced')
        code = ('import json,urllib.request;'
                'v=json.load(urllib.request.urlopen("http://127.0.0.1:8099/healthz",timeout=25));'
                'assert v["ready"] and v["scope_count"]>0')
        self.docker.call('exec', RELAY_NAME, 'python', '-c', code, timeout=30)

    def switch(self, agent: str, relay: str, expected: str, override: Path) -> None:
        override.write_text(json.dumps({'services': {
            'drivemby-agent': {'image': agent, 'pull_policy': 'never'},
            'drivemby-size-relay': {'image': relay, 'pull_policy': 'never'},
        }}))
        override.chmod(0o600)
        self.docker.compose('stop', 'drivemby-size-relay', 'drivemby-agent')
        for service in ('drivemby-agent', 'drivemby-size-relay'):
            self.docker.compose('up', '-d', '--no-build', '--no-deps', '--force-recreate', '--pull', 'never', service, override=override)
        self.ready(expected)

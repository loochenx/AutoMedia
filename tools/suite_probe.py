"""Exercise candidate relay networking with synthetic identities and fake cloud."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import time

from agent_group import AGENT_NAME


def cleanup_probes(docker, batch: Path):
    for suffix in ('relay', 'agent', 'fixture'):
        name = 'automedia-suite-probe-' + batch.name + '-' + suffix
        try:
            value = docker.inspect(name)
        except (OSError, subprocess.CalledProcessError):
            continue
        if (value['Config'].get('Labels') or {}).get('automedia.suite.probe') != batch.name:
            raise RuntimeError('suite_probe_owner_mismatch')
        docker.call('rm', '-f', name)


def probe_suite(owner, images: dict, batch: Path):
    docker = owner.docker
    docker.call('run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--tmpfs', '/tmp:size=8m', '--tmpfs', '/data:size=1m', images['updater'], '--self-test')
    cleanup_probes(docker, batch)
    root = batch / 'synthetic'
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(mode=0o700)
    docker.call('run', '--rm', '--network', 'none', '--cap-drop', 'ALL', '--read-only',
                '--tmpfs', '/tmp:size=8m', '--tmpfs', '/data:size=1m', '-v', str(root) + ':/fixture',
                '--entrypoint', 'python', images['updater'], '/controller/drivemby_size_relay_fixture.py',
                'prepare', '/fixture')
    # Copy only the published synthetic fixture program, never deployment inputs.
    extract = 'automedia-suite-probe-' + batch.name + '-fixture'
    try:
        docker.call('create', '--name', extract, '--label', 'automedia.suite.probe=' + batch.name, '--network', 'none', '--tmpfs', '/data:size=1m', images['updater'])
        docker.call('cp', extract + ':/controller/drivemby_size_relay_fixture.py', root / 'fixture.py')
    finally:
        docker.call('rm', extract)
    (root / 'results').mkdir()
    agent = 'automedia-suite-probe-' + batch.name + '-agent'
    relay = 'automedia-suite-probe-' + batch.name + '-relay'
    common = ['--label', 'automedia.suite.probe=' + batch.name, '--cap-drop', 'ALL',
              '--cap-add', 'DAC_OVERRIDE', '--security-opt', 'no-new-privileges:true', '--tmpfs', '/tmp:size=8m']
    try:
        docker.call('run', '-d', '--name', agent, '--network', 'bridge', *common,
                    '-v', str(root / 'agent-data') + ':/data', '-v', str(root / 'media') + ':/media:ro',
                    '-e', 'DRIVEMBY_URL=http://127.0.0.1:8099', docker.inspect(AGENT_NAME)['Image'])
        docker.call('run', '-d', '--name', relay, '--network', 'container:' + agent, *common,
                    '--cap-add', 'NET_ADMIN', '--cap-add', 'SETPCAP', '--read-only', '--tmpfs', '/data:size=1m',
                    '-e', 'PYTHONPATH=/app', '-v', str(root) + ':/fixture:ro',
                    '-v', str(root / 'media') + ':/media:ro', '-v', str(root / 'status') + ':/fixture/status',
                    '-v', str(root / 'results') + ':/fixture/results',
                    '--entrypoint', '/usr/local/sbin/automedia-relay-init.sh', images['relay'],
                    'python', '/fixture/fixture.py', 'serve', '/fixture', '--result-dir', '/fixture/results')
        code = ('import json,urllib.request;'
                'v=json.load(urllib.request.urlopen("http://127.0.0.1:8099/healthz",timeout=5));'
                'assert v["ready"] and v["scope_count"]==4 and v["rewritten_nodes"]>=4')
        for attempt in range(45):
            try:
                docker.call('exec', relay, 'python', '-c', code, timeout=10)
                break
            except (OSError, subprocess.SubprocessError):
                if attempt == 44:
                    raise RuntimeError('synthetic_relay_not_ready') from None
                time.sleep(2)
        for name in (agent, relay):
            fields = dict(line.split(':', 1) for line in docker.call('exec', name, 'cat', '/proc/1/status', capture=True).decode().splitlines() if ':' in line)
            if (any(fields.get(key, '').strip() != '0000000000000002' for key in ('CapEff', 'CapPrm', 'CapBnd'))
                    or fields.get('NoNewPrivs', '').strip() != '1'):
                raise RuntimeError('synthetic_capability_mismatch')
        rules = docker.call('exec', relay, '/usr/sbin/iptables-nft', '-t', 'nat', '-S', capture=True).decode()
        if rules.count('-A OUTPUT -j MA_AGENT_HAIRPIN') != 1:
            raise RuntimeError('synthetic_network_rule_invalid')
        (batch / 'probe-result.json').write_text(json.dumps({'relay': True, 'updater': True, 'rewritten': 4, 'realCloud': False}))
    finally:
        cleanup_probes(docker, batch)

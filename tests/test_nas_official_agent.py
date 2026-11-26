"""Topology migration accepts only the reviewed two-service delta."""
import copy
import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def migration(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('nas_official_agent')


def config_pair(module):
    live = {'services': {name: {'image': 'old-' + name, 'network_mode': 'bridge'}
                        for name in ('automedia', 'drivemby-agent', 'drivemby-size-relay', 'pansou', 'update-controller')}}
    live['services']['drivemby-agent']['cap_add'] = ['NET_ADMIN', 'SETPCAP', 'DAC_OVERRIDE']
    live['services']['drivemby-size-relay']['cap_add'] = ['DAC_OVERRIDE']
    candidate = copy.deepcopy(live)
    candidate['services']['drivemby-agent'].update(image=module.AGENT_IMAGE, pull_policy='always', cap_add=['DAC_OVERRIDE'])
    candidate['services']['drivemby-size-relay'].update(image='new-relay', cap_add=['NET_ADMIN', 'SETPCAP', 'DAC_OVERRIDE'])
    return live, candidate


def test_migration_allows_only_official_agent_and_relay_initializer(migration):
    live, candidate = config_pair(migration)
    original = json.dumps(live)
    original_candidate = json.dumps(candidate)
    migration.validate_change(live, candidate, 'new-relay')
    assert json.dumps(live) == original
    assert json.dumps(candidate) == original_candidate


@pytest.mark.parametrize('change', ['media', 'network', 'caps', 'extra_service', 'port'])
def test_migration_rejects_unrelated_changes(migration, change):
    live, candidate = config_pair(migration)
    if change == 'media': candidate['services']['automedia']['volumes'] = [{'source': '/wrong', 'target': '/media'}]
    elif change == 'network': candidate['services']['drivemby-agent']['network_mode'] = 'host'
    elif change == 'caps': candidate['services']['drivemby-agent']['cap_add'].append('NET_ADMIN')
    elif change == 'extra_service': candidate['services']['unused'] = {'image': 'other'}
    else: candidate['services']['drivemby-agent']['ports'] = ['8097:8097']
    with pytest.raises(RuntimeError): migration.validate_change(live, candidate, 'new-relay')

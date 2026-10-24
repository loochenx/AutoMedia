"""Whole-library presentation settings persist independently of legacy gates."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.config import AppConfig, AppPaths
from app.services.drivemby_observation_config import binding_for, prepare_observation_config
from app.services.settings import SettingsApplicationService


def mapping(root):
    return {'enabled':True,'sourceId':'source','localRoot':str(root),
        'fileBaseURL':'http://nas:8097','redirectFrom':'http://old:11580',
        'redirectTo':'http://new:11580'}


@pytest.mark.parametrize('mutation', [
    {'kind':'tv'}, {'tmdbId':1}, {'enabled':1}, {'sourceId':''},
    {'localRoot':'/somewhere-else'}, {'fileBaseURL':'bad-url'},
])
def test_invalid_or_work_scoped_observation_settings_are_rejected(tmp_path, mutation):
    with pytest.raises(ValueError):
        prepare_observation_config({**mapping(tmp_path), **mutation}, str(tmp_path))


def test_settings_service_persists_full_observation_without_enabling_legacy_pilot(tmp_path, monkeypatch):
    observer = Mock()
    runtime = SimpleNamespace(config=AppConfig(localMediaRoot=str(tmp_path)),
        reload_config=lambda:None,api_jobs=SimpleNamespace(presentation=observer))
    monkeypatch.setattr('app.services.settings.CredentialStore.load', lambda: {
        'drivemby.access_token':'private-test-token','drivemby.user_id':'user'})
    saved = []
    monkeypatch.setattr('app.services.settings.save_config_and_secrets', lambda cfg,secrets:saved.append(cfg))
    target, warning = asyncio.run(SettingsApplicationService(runtime).update({'drivembyObservation':mapping(tmp_path)}))
    assert warning is None and target.drivembyObservation == mapping(tmp_path)
    assert 'drivembyPilot' not in target.to_dict()
    observer.configuration_changed.assert_called_once()
    monkeypatch.setattr(AppPaths, 'CONFIG', tmp_path/'config.json')
    AppPaths.CONFIG.write_text(json.dumps(saved[0].to_dict()))
    assert AppConfig.load().drivembyObservation == mapping(tmp_path)


def test_enabled_observation_requires_credentials_even_with_legacy_pilot_disabled(tmp_path, monkeypatch):
    runtime = SimpleNamespace(config=AppConfig(localMediaRoot=str(tmp_path)))
    monkeypatch.setattr('app.services.settings.CredentialStore.load', lambda:{})
    with pytest.raises(ValueError, match='有效连接'):
        SettingsApplicationService(runtime)._prepare({'drivembyObservation':mapping(tmp_path)}, None)


def test_legacy_observation_defaults_to_gateway_without_changing_persisted_mapping(tmp_path):
    value = mapping(tmp_path)
    assert prepare_observation_config(value, str(tmp_path)) == value
    assert binding_for(value).entry_mode == 'gateway'


def test_agent_direct_preserves_explicit_private_probe_and_public_identity(tmp_path):
    value = {**mapping(tmp_path), 'entryMode': 'agent-direct',
             'fileProbeURL': 'http://172.17.0.1:18097'}
    prepared = prepare_observation_config(value, str(tmp_path))
    assert prepared == value
    binding = binding_for(prepared)
    assert binding.entry_mode == 'agent-direct'
    assert binding.file_base_url == value['fileBaseURL']
    assert binding.file_probe_url == 'http://172.17.0.1:18097'


@pytest.mark.parametrize('changes', [
    {'entryMode': 'agent-direct'},
    {'entryMode': 'agent-direct', 'fileProbeURL': ''},
    {'entryMode': 'agent-direct', 'fileProbeURL': 'http://user:pass@172.17.0.1:18097'},
    {'entryMode': 'agent-direct', 'fileProbeURL': 'http://172.17.0.1:18097/f'},
    {'entryMode': 'other', 'fileProbeURL': 'http://172.17.0.1:18097'},
    {'entryMode': None},
])
def test_invalid_agent_direct_mode_or_private_probe_is_rejected(tmp_path, changes):
    with pytest.raises(ValueError, match='独立观察映射无效'):
        prepare_observation_config({**mapping(tmp_path), **changes}, str(tmp_path))


def test_https_default_port_mapping_is_valid(tmp_path):
    value = {**mapping(tmp_path), 'entryMode': 'agent-direct',
             'fileBaseURL': 'https://drivemby.fn.250410.xyz',
             'redirectFrom': 'https://mv.fn.250410.xyz:443',
             'redirectTo': 'https://mv.fn.250410.xyz',
             'fileProbeURL': 'http://172.17.0.1:18097'}
    assert prepare_observation_config(value, str(tmp_path)) == value

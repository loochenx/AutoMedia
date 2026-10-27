"""Only complete immutable release sets can authorize suite updates."""
import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def catalog_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('release_catalog')


def payload(module):
    return {'schema': 1, 'protocol': 2, 'revision': 'a' * 40,
            'images': {role: module.REPOSITORY + '@sha256:' + str(i) * 64 for i, role in enumerate(module.ROLES, 1)}}


def test_roundtrip_catalog_is_digest_only(catalog_module):
    value = payload(catalog_module)
    assert catalog_module.Catalog.parse(json.dumps(value).encode()).payload() == value


@pytest.mark.parametrize('fault', ['missing', 'protocol', 'tag', 'foreign', 'revision', 'extra', 'oversize'])
def test_invalid_catalog_rejected_before_docker(fault, catalog_module):
    value = payload(catalog_module)
    if fault == 'missing': del value['images']['hold']
    elif fault == 'protocol': value['protocol'] = 3
    elif fault == 'tag': value['images']['normal'] = catalog_module.REPOSITORY + ':latest'
    elif fault == 'foreign': value['images']['normal'] = 'evil.invalid/app@sha256:' + '0' * 64
    elif fault == 'revision': value['revision'] = 'latest'
    elif fault == 'extra': value['shell'] = 'touch /data/marker'
    raw = b'x' * 65537 if fault == 'oversize' else json.dumps(value).encode()
    with pytest.raises(ValueError): catalog_module.Catalog.parse(raw)


@pytest.mark.parametrize('fault', ['revision', 'role', 'platform', 'entrypoint'])
def test_catalog_checks_actual_image_role_and_program(fault, catalog_module):
    catalog = catalog_module.Catalog.parse(json.dumps(payload(catalog_module)).encode())
    metadata = {'Id': 'sha256:' + '1' * 64, 'Os': 'linux', 'Architecture': 'amd64',
                'Config': {'Entrypoint': ['python', '/controller/system_update_controller.py'],
                           'Labels': {'org.opencontainers.image.revision': catalog.revision, 'io.mediaauto.role': 'updater'}}}
    catalog.validate_image('updater', metadata)
    if fault == 'revision': metadata['Config']['Labels']['org.opencontainers.image.revision'] = 'b' * 40
    elif fault == 'role': metadata['Config']['Labels']['io.mediaauto.role'] = 'normal'
    elif fault == 'platform': metadata['Architecture'] = 'arm64'
    else: metadata['Config']['Entrypoint'] = ['sh', '-c', 'unknown']
    with pytest.raises(ValueError): catalog.validate_image('updater', metadata)

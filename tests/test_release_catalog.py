"""Only complete immutable release sets can authorize suite updates."""
import importlib
import json
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def catalog_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('release_catalog')


def payload(module):
    return {'schema': 1, 'protocol': 2, 'revision': 'a' * 40,
            'images': {role: module.REPOSITORY + '@sha256:' + str(i) * 64 for i, role in enumerate(("normal", "hold", "relay", "updater"), 1)}}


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
                           'Labels': {'org.opencontainers.image.revision': catalog.revision, 'io.automedia.role': 'updater'}}}
    catalog.validate_image('updater', metadata)
    if fault == 'revision': metadata['Config']['Labels']['org.opencontainers.image.revision'] = 'b' * 40
    elif fault == 'role': metadata['Config']['Labels']['io.automedia.role'] = 'normal'
    elif fault == 'platform': metadata['Architecture'] = 'arm64'
    else: metadata['Config']['Entrypoint'] = ['sh', '-c', 'unknown']
    with pytest.raises(ValueError): catalog.validate_image('updater', metadata)


def release_metadata(catalog):
    result = {}
    for role, reference in catalog.images.items():
        entry = {'relay': ['/usr/local/sbin/automedia-relay-init.sh', 'python', '-m', 'app.services.drivemby_size_relay'],
                 'updater': ['python', '/controller/system_update_controller.py']}.get(role, [])
        result[reference] = {'Id': reference.split('@')[1], 'Os': 'linux', 'Architecture': 'amd64',
                             'Config': {'Entrypoint': entry, 'Env': [name + '=true' for name in
                                 ('AUTOMEDIA_DISABLE_WORKER', 'AUTOMEDIA_ASSET_DELIVERY_HOLD', 'AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD')] if role == 'hold' else [],
                                        'Labels': {'org.opencontainers.image.revision': catalog.revision,
                                                   'org.opencontainers.image.version': 'v4.0.21', 'io.automedia.role': role}}}
    return result


def test_downloads_overlap_with_two_workers_before_any_validation(catalog_module):
    from threading import Barrier, Lock
    from types import SimpleNamespace

    catalog = catalog_module.Catalog.parse(json.dumps(payload(catalog_module)).encode())
    images = release_metadata(catalog)
    barrier, lock = Barrier(2, timeout=5), Lock()
    active, maximum, completed = 0, 0, []

    def pull(command, reference):
        nonlocal active, maximum
        assert command == 'pull'
        with lock:
            active += 1
            maximum = max(maximum, active)
        barrier.wait()
        with lock:
            active -= 1
            completed.append(reference)

    def inspect(reference):
        if reference in images and reference not in completed:
            raise subprocess.CalledProcessError(1, ['docker', 'image', 'inspect', reference])
        assert len(completed) == 4
        return images.get(reference) or next(value for value in images.values() if value['Id'] == reference)

    frozen = catalog_module.freeze_images(SimpleNamespace(call=pull, image=inspect), catalog)
    assert maximum == 2
    assert frozen == {role: images[reference]['Id'] for role, reference in catalog.images.items()}


@pytest.mark.parametrize('fault', ['download', 'role', 'version', 'hold'])
def test_parallel_download_failure_or_invalid_set_never_accepted(catalog_module, fault):
    from types import SimpleNamespace

    catalog = catalog_module.Catalog.parse(json.dumps(payload(catalog_module)).encode())
    images = release_metadata(catalog)
    hold = images[catalog.images['hold']]
    if fault == 'role':
        hold['Config']['Labels']['io.automedia.role'] = 'normal'
    elif fault == 'version':
        hold['Config']['Labels']['org.opencontainers.image.version'] = 'v4.0.20'
    elif fault == 'hold':
        hold['Config']['Env'] = []

    downloaded = set()

    def pull(command, reference):
        if fault == 'download' and reference == catalog.images['hold']:
            raise RuntimeError('download failed')
        downloaded.add(reference)

    def inspect(reference):
        if reference in images and reference not in downloaded:
            raise subprocess.CalledProcessError(1, ['docker', 'image', 'inspect', reference])
        assert fault != 'download', 'A failed download must prevent validation'
        return images.get(reference) or next(value for value in images.values() if value['Id'] == reference)

    with pytest.raises((ValueError, RuntimeError)):
        catalog_module.freeze_images(SimpleNamespace(call=pull, image=inspect), catalog)


def test_cached_set_does_not_download_but_still_validates(catalog_module):
    from types import SimpleNamespace

    catalog = catalog_module.Catalog.parse(json.dumps(payload(catalog_module)).encode())
    images = release_metadata(catalog)

    def inspect(reference):
        return images.get(reference) or next(value for value in images.values() if value['Id'] == reference)

    def forbidden(*args):
        pytest.fail('Cached updates must not access the registry')

    docker = SimpleNamespace(call=forbidden, image=inspect)
    assert len(catalog_module.freeze_images(docker, catalog, pull=False)) == 4
    images.pop(catalog.images['hold'])
    with pytest.raises((KeyError, StopIteration)):
        catalog_module.freeze_images(docker, catalog, pull=False)


def test_channel_catalogs_and_pinned_acceptance(catalog_module, monkeypatch):
    monkeypatch.delenv('AUTOMEDIA_RELEASE_CATALOG', raising=False)
    repo = 'ghcr.io/loochenx/automedia'
    assert catalog_module.catalog_source('stable') == repo + ':release-latest'
    assert catalog_module.catalog_source('beta') == repo + ':release-beta'
    monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', '')
    assert catalog_module.catalog_source('stable') == repo + ':release-latest'
    assert catalog_module.catalog_source('beta') == repo + ':release-beta'
    pinned = repo + ':release-beta-' + 'b' * 40
    monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', pinned)
    assert catalog_module.catalog_source('beta') == pinned
    monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', 'registry.invalid/project:release-beta')
    with pytest.raises(ValueError, match='source_invalid'):
        catalog_module.catalog_source('beta')


def test_current_protocol_only_publishes_normal_and_compatible_hold(catalog_module, monkeypatch, tmp_path):
    import sys
    import publish_release_set
    from types import SimpleNamespace

    references = []

    def resolve(reference):
        references.append(reference)
        return catalog_module.REPOSITORY + "@sha256:" + str(len(references)) * 64

    revision, output = "a" * 40, tmp_path / "release-set.json"
    monkeypatch.setattr(publish_release_set, "resolve", resolve)
    monkeypatch.setattr(sys, "argv", ["publish", "--revision", revision, "--output", str(output), "--beta"])
    publish_release_set.main()
    assert references == [f"{catalog_module.REPOSITORY}:beta-{role}-{revision}" for role in ("sha", "hold")]
    record = catalog_module.Catalog.parse(output.read_bytes())
    assert record.protocol == 4 and set(record.images) == {"normal", "hold"}
    images = release_metadata(record)
    docker = SimpleNamespace(image=lambda value: next(
        item for key, item in images.items() if value in (key, item["Id"])
    ))
    assert set(catalog_module.freeze_images(docker, record, pull=False)) == {"normal", "hold"}

    legacy = payload(catalog_module)
    legacy["protocol"] = 3
    del legacy["images"]["updater"]
    assert catalog_module.Catalog.parse(json.dumps(legacy).encode()).payload() == legacy
    with pytest.raises(ValueError, match="catalog_contract_invalid"):
        catalog_module.Catalog.parse(json.dumps({
            **legacy, "protocol": record.protocol,
        }).encode())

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
    return {'schema': 1, 'protocol': 4, 'revision': 'a' * 40,
            'images': {role: module.REPOSITORY + '@sha256:' + str(i) * 64 for i, role in enumerate(("normal", "hold"), 1)}}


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


def test_channel_catalogs_and_pinned_acceptance(catalog_module, monkeypatch):
    monkeypatch.delenv('AUTOMEDIA_RELEASE_CATALOG', raising=False)
    monkeypatch.delenv('AUTOMEDIA_RELEASE_REPOSITORY', raising=False)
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


def test_docker_hub_catalog_keeps_both_images_in_its_own_repository(catalog_module, monkeypatch):
    repository = catalog_module.DOCKER_HUB_REPOSITORY
    monkeypatch.setenv('AUTOMEDIA_RELEASE_REPOSITORY', repository)
    assert catalog_module.catalog_source('stable') == f'{repository}:release-latest'
    assert catalog_module.catalog_source('beta') == f'{catalog_module.REPOSITORY}:release-beta'
    value = payload(catalog_module)
    for role in value['images']:
        value['images'][role] = value['images'][role].replace(catalog_module.REPOSITORY, repository)
    assert catalog_module.Catalog.parse(json.dumps(value).encode(), repository=repository).images == value['images']
    with pytest.raises(ValueError, match='catalog_image_not_allowed'):
        catalog_module.Catalog.parse(json.dumps(value).encode(), repository=catalog_module.REPOSITORY)
    value['images']['hold'] = payload(catalog_module)['images']['hold']
    with pytest.raises(ValueError, match='catalog_image_not_allowed'):
        catalog_module.Catalog.parse(json.dumps(value).encode())


@pytest.mark.parametrize('registry, beta', [('ghcr.io', True), ('docker.io', False)])
def test_current_protocol_only_publishes_normal_and_compatible_hold(catalog_module, monkeypatch, tmp_path, registry, beta):
    import sys
    import publish_release_set

    references = []
    repository = f'{registry}/loochenx/automedia'

    def resolve(reference):
        references.append(reference)
        return repository + "@sha256:" + str(len(references)) * 64

    revision, output = "a" * 40, tmp_path / "release-set.json"
    monkeypatch.setattr(publish_release_set, "resolve", resolve)
    args = ["publish", "--repository", repository, "--revision", revision, "--output", str(output)]
    monkeypatch.setattr(sys, "argv", [*args, "--beta"] if beta else args)
    publish_release_set.main()
    prefix = "beta-" if beta else ""
    assert references == [f"{repository}:{prefix}{role}-{revision}" for role in ("sha", "hold")]
    record = catalog_module.Catalog.parse(output.read_bytes())
    assert record.protocol == 4 and set(record.images) == {"normal", "hold"}


@pytest.mark.parametrize("protocol, retired_roles", [(2, ("relay", "updater")), (3, ("relay",)), (4, ("relay",))])
def test_historical_release_formats_are_rejected(catalog_module, protocol, retired_roles):
    value = payload(catalog_module)
    value["protocol"] = protocol
    value["images"].update({role: value["images"]["normal"] for role in retired_roles})
    with pytest.raises(ValueError, match="catalog_contract_invalid"):
        catalog_module.Catalog.parse(json.dumps(value).encode())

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


def test_catalog_source_and_pinned_acceptance(catalog_module, monkeypatch):
    monkeypatch.delenv('AUTOMEDIA_RELEASE_CATALOG', raising=False)
    assert catalog_module.catalog_source() == 'docker.io/loochenx/automedia:release-latest'
    monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', '')
    assert catalog_module.catalog_source() == 'docker.io/loochenx/automedia:release-latest'
    pinned = 'docker.io/loochenx/automedia:release-' + 'b' * 40
    monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', pinned)
    assert catalog_module.catalog_source() == pinned
    for invalid in ('registry.invalid/project:release-latest', 'docker.io/loochenx/automedia:release-beta'):
        monkeypatch.setenv('AUTOMEDIA_RELEASE_CATALOG', invalid)
        with pytest.raises(ValueError, match='source_invalid'):
            catalog_module.catalog_source()


def test_current_protocol_only_publishes_normal_and_compatible_hold(catalog_module, monkeypatch, tmp_path):
    import sys
    import publish_release_set

    references = []
    repository = 'docker.io/loochenx/automedia'

    def resolve(reference):
        references.append(reference)
        return repository + "@sha256:" + str(len(references)) * 64

    revision, output = "a" * 40, tmp_path / "release-set.json"
    monkeypatch.setattr(publish_release_set, "resolve", resolve)
    args = ["publish", "--revision", revision, "--output", str(output)]
    monkeypatch.setattr(sys, "argv", args)
    publish_release_set.main()
    assert references == [f"{repository}:{role}-{revision}" for role in ("sha", "hold")]
    record = catalog_module.Catalog.parse(output.read_bytes())
    assert record.protocol == 4 and set(record.images) == {"normal", "hold"}


@pytest.mark.parametrize("protocol, retired_roles", [(2, ("relay", "updater")), (3, ("relay",)), (4, ("relay",))])
def test_historical_release_formats_are_rejected(catalog_module, protocol, retired_roles):
    value = payload(catalog_module)
    value["protocol"] = protocol
    value["images"].update({role: value["images"]["normal"] for role in retired_roles})
    with pytest.raises(ValueError, match="catalog_contract_invalid"):
        catalog_module.Catalog.parse(json.dumps(value).encode())

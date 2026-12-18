"""Only complete immutable release sets can authorize suite updates."""
import importlib
from io import BytesIO
import json
from pathlib import Path
import tarfile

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


def test_release_promotion_keeps_each_version_and_does_not_move_pointers_back(catalog_module, monkeypatch):
    import publish_release_set as publish

    registry = {}
    releases = {}
    calls = []
    compatible = catalog_module.runtime_catalog_tag('f' * 64)
    other_runtime = catalog_module.runtime_catalog_tag('e' * 64)

    def create(command, *, check):
        assert check and command[:5] == ['docker', 'buildx', 'imagetools', 'create', '--prefer-index=false']
        digest = command[-1]
        for reference in command[6:-1:2]:
            tag = reference.rsplit(':', 1)[1]
            registry[tag] = releases[digest]
            calls.append(tag)

    monkeypatch.setattr(publish, '_published_release', registry.get)
    monkeypatch.setattr(publish.subprocess, 'run', create)

    def accepted(version, revision, runtime_tag):
        releases[revision + '-normal'] = releases[revision + '-catalog'] = (publish._version_number(version), revision)
        publish.publish_pointers(version, revision, revision + '-normal', revision + '-catalog', runtime_tag)

    # Publication does not read the branch tip. Version order can differ from acceptance order.
    accepted('v4.0.100', 'b' * 40, compatible)
    accepted('v4.0.99', 'a' * 40, compatible)
    accepted('v4.0.98', 'c' * 40, other_runtime)
    assert calls == ['v4.0.100', compatible, 'latest', 'release-latest',
                     'v4.0.99', 'v4.0.98', other_runtime]
    assert registry['latest'] == registry['release-latest'] == registry[compatible] == registry['v4.0.100']

    # A newer run interrupted between writes can be retried without letting an older one move either global tag.
    registry['latest'] = ((4, 0, 101), 'd' * 40)
    accepted('v4.0.100', 'b' * 40, compatible)
    assert registry['latest'][0] == (4, 0, 101)
    assert registry['release-latest'][0] == (4, 0, 100)
    accepted('v4.0.101', 'd' * 40, compatible)
    assert registry['latest'] == registry['release-latest'] == registry[compatible]

    with pytest.raises(ValueError, match='published_pointer_version_conflict'):
        accepted('v4.0.101', 'e' * 40, compatible)
    assert registry['v4.0.101'][1] == 'd' * 40


def test_published_catalog_version_comes_from_its_code_record(catalog_module, monkeypatch):
    import publish_release_set as publish

    revision, runtime = 'a' * 40, 'b' * 64
    record = json.dumps(dict(schema=1, revision=revision, version='v4.0.57', runtime=runtime,
                             backend='c' * 64, package='d' * 64, index='e' * 64)).encode()
    archive = BytesIO()
    with tarfile.open(fileobj=archive, mode='w') as tar:
        entry = tarfile.TarInfo('code-release.json')
        entry.size = len(record)
        tar.addfile(entry, BytesIO(record))

    def read(command, **_):
        if Path(command[0]).name == 'registry_tag_exists.sh':
            return 'true\n'
        if command[1:3] == ['image', 'inspect']:
            return json.dumps({'io.automedia.role': 'catalog', 'org.opencontainers.image.revision': revision})
        if command[1] == 'create':
            return 'catalog-container\n'
        assert command[1:] == ['cp', 'catalog-container:/code-release.json', '-']
        return archive.getvalue()

    commands = []
    monkeypatch.setattr(publish.subprocess, 'check_output', read)
    monkeypatch.setattr(publish.subprocess, 'run', lambda command, *, check: commands.append(command))
    assert publish._published_release(catalog_module.runtime_catalog_tag(runtime)) == ((4, 0, 57), revision)
    with pytest.raises(ValueError, match='published_pointer_mismatch'):
        publish._published_release(catalog_module.runtime_catalog_tag('0' * 64))
    assert commands.count(['docker', 'rm', 'catalog-container']) == 2


@pytest.mark.parametrize("protocol, retired_roles", [(2, ("relay", "updater")), (3, ("relay",)), (4, ("relay",))])
def test_historical_release_formats_are_rejected(catalog_module, protocol, retired_roles):
    value = payload(catalog_module)
    value["protocol"] = protocol
    value["images"].update({role: value["images"]["normal"] for role in retired_roles})
    with pytest.raises(ValueError, match="catalog_contract_invalid"):
        catalog_module.Catalog.parse(json.dumps(value).encode())

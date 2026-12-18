"""Public versions must be source-backed labels, never derived image identities."""

import json
from pathlib import Path
import tomllib
from urllib.parse import unquote, urlsplit

import pytest

from app.version import VERSION, image_version, version_label


@pytest.mark.parametrize("raw,expected", [
    ("4.0.1", "v4.0.1"), ("v4.0.1", "v4.0.1"), ("0.1.0", "v0.1.0"),
    ("a" * 40, None), ("sha256:" + "a" * 64, None), ("main", None),
    ("latest", None), ("v04.0.1", None), ("4.0", None), (None, None),
])
def test_only_release_numbers_are_display_versions(raw, expected):
    assert version_label(raw) == expected


def test_image_version_never_falls_back_to_revision_or_digest():
    metadata = {"Id": "sha256:" + "a" * 64, "Config": {"Labels": {
        "org.opencontainers.image.revision": "b" * 40,
        "org.opencontainers.image.version": "main",
    }}}
    assert image_version(metadata) is None
    metadata["Config"]["Labels"]["org.opencontainers.image.version"] = "4.0.1"
    assert image_version(metadata) == "v4.0.1"


def test_source_and_package_versions_cannot_drift():
    root = Path(__file__).parents[1]
    assert version_label(VERSION) == "v" + VERSION
    assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == VERSION
    assert json.loads((root / "WebFrontend/package.json").read_text())["version"] == VERSION
    lock = json.loads((root / "WebFrontend/package-lock.json").read_text())
    assert lock["version"] == lock["packages"][""]["version"] == VERSION
    workflow = (root / ".github/workflows/publish.yml").read_text()
    assert 'run_path("app/version.py")["VERSION"]' in workflow
    builder = (root / "tools/build_ffprobe_release.sh").read_text()
    assert 'VERSION: ${{ steps.release.outputs.version }}' in workflow
    assert '--build-arg "AUTOMEDIA_VERSION=$VERSION"' in builder
    assert builder.index('python3 tools/ffprobe_release_source.py') < builder.index('docker push')
    assert workflow.index('python3 tools/ffprobe_release_source.py') < workflow.index(
        'publish_pointers(*sys.argv[1:])'
    )
    assert 'if [ "$actual" != "$VERSION $REVISION" ]; then' in workflow
    assert 'if [ "$actual" != "$REVISION" ]; then' in workflow
    assert 'publish_pointers(*sys.argv[1:])' in workflow
    assert 'git/ref/heads/main' not in workflow
    assert '    concurrency:\n      group: publish-runtime\n      queue: max' in workflow


def test_npm_registry_dependency_tarball_matches_locked_version():
    root = Path(__file__).parents[1]
    lock = json.loads((root / "WebFrontend/package-lock.json").read_text())
    mismatches = []
    for name, package in lock["packages"].items():
        resolved = urlsplit(package.get("resolved", ""))
        version = package.get("version")
        if resolved.hostname != "registry.npmjs.org" or "/-/" not in resolved.path or not version:
            continue
        tarball = unquote(resolved.path).rsplit("/", 1)[-1]
        if not tarball.endswith(f"-{version}.tgz"):
            mismatches.append((name, version, tarball))
    assert not mismatches


@pytest.mark.parametrize('labels,created,expected', [
    ({'org.opencontainers.image.version': 'main', 'org.opencontainers.image.created': '2026-10-08T15:12:10.118Z'}, '2026-10-09T00:00:00Z', '滚动构建 2026-10-08'),
    ({'org.opencontainers.image.version': 'v0.3.5'}, '2026-10-10T15:10:03Z', 'v0.3.5'),
    ({'org.label-schema.version': '0.3.5'}, None, 'v0.3.5'),
    ({'org.opencontainers.image.version': 'latest'}, '2026-10-10T15:10:03.888034196Z', '滚动构建 2026-10-10'),
    ({'org.opencontainers.image.created': 'bad'}, '2026-10-10T15:10:03Z', '滚动构建 2026-10-10'),
    ({}, '2026-10-10', None), ({}, '2026-02-31T00:00:00Z', None),
    ({'org.opencontainers.image.revision': 'a' * 40}, None, None),
])
def test_official_rolling_images_use_valid_build_dates_not_fake_versions(labels, created, expected):
    from app.version import official_image_version
    metadata = {'Created': created, 'Config': {'Labels': labels}}
    assert official_image_version(metadata) == expected
    if expected and expected.startswith('滚动'):
        assert image_version(metadata) is None  # strict suite validation stays strict


def test_official_tag_fallback_is_explicit_and_never_displays_hash_tags():
    from app.version import official_image_version
    metadata = {'Created': '2026-10-08T15:12:14Z', 'Config': {'Labels': {'org.opencontainers.image.version': 'main'}}}
    assert official_image_version(metadata, tag='latest') == 'Tag latest · 构建 2026-10-08'
    assert official_image_version({'Config': {}}, tag='latest') == 'Tag latest'
    assert official_image_version({'Config': {}}, tag='sha-' + 'a' * 40) is None
    metadata['Config']['Labels']['org.opencontainers.image.version'] = 'v0.3.5'
    assert official_image_version(metadata, tag='latest') == 'v0.3.5'


def test_beta_label_is_tied_to_revision_and_stays_out_of_stable_versions():
    value = 'v4.0.38-beta.abcdef123456'
    labels = {'org.opencontainers.image.version': value, 'org.opencontainers.image.revision': 'abcdef123456' + '0' * 28}
    assert version_label(value) is None
    assert image_version({'Config': {'Labels': labels}}) == value
    labels['org.opencontainers.image.revision'] = 'f' * 40
    assert image_version({'Config': {'Labels': labels}}) is None

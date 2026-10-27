"""Public versions must be source-backed labels, never derived image identities."""

import json
from pathlib import Path
import tomllib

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
    assert 'MEDIAAUTO_VERSION=${{ steps.release.outputs.version }}' in workflow
    assert 'if [ "$actual" != "$VERSION" ]; then' in workflow
    assert 'if [ "$actual" != "$REVISION" ]; then' in workflow
    assert '--tag "$IMAGE:$VERSION" "$IMAGE:sha-$REVISION"' in workflow

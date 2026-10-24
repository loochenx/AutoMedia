"""The real upload command strips macOS helpers; freeze rejects dirty trees."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tarfile

import pytest

from tools.nas_release import SOURCE_DIRS, source_hashes


DEPLOY = Path(__file__).parents[1] / "tools/deploy-nas.sh"


def deploy_archive(root: Path) -> bytes:
    script = DEPLOY.read_text()
    beginning = script.index("    COPYFILE_DISABLE=1 tar ")
    command = script[beginning:script.index("\n) | remote", beginning)]
    # A hostile inherited setting must not re-enable BSD tar copyfile support.
    environment = dict(os.environ, COPYFILE_DISABLE="0")
    return subprocess.run(
        ["bash", "-c", command], cwd=root, env=environment,
        capture_output=True, check=True,
    ).stdout


@pytest.mark.parametrize("folder", SOURCE_DIRS)
@pytest.mark.parametrize("name", ["._module.py", ".DS_Store"])
def test_source_freeze_rejects_macos_helpers_in_every_deployed_directory(tmp_path, folder, name):
    path = tmp_path / folder / "nested" / name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"macOS helper")
    with pytest.raises(RuntimeError, match="AppleDouble/.DS_Store"):
        source_hashes(tmp_path)


@pytest.mark.parametrize("name", ["._nested", ".DS_Store"])
def test_source_freeze_rejects_helper_directories_including_ignored_caches(tmp_path, name):
    path = tmp_path / "app" / "__pycache__" / name / "module.py"
    path.parent.mkdir(parents=True)
    path.write_text("helper contents")
    with pytest.raises(RuntimeError, match="AppleDouble/.DS_Store"):
        source_hashes(tmp_path)


def test_deploy_archive_removes_existing_helpers_and_freezes_exact_clean_bytes(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    contents = {
        "app/main.py": b"print('source')\n",
        "WebFrontend/dist/index.html": b"<main>current</main>",
        "contracts/api.openapi.json": b'{"openapi":"3.1.0"}',
        "docs/DS_Store-guide.md": b"ordinary source filename",
        "docs/archive._valid.md": b"another ordinary filename",
        "Dockerfile": b"FROM python:3.12\n",
    }
    for relative, value in contents.items():
        target = original / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(value)
    for relative in (
        ".DS_Store", "._Dockerfile", "app/._main.py", "app/nested/.DS_Store",
        "WebFrontend/dist/._index.html", "docs/._directory/notes.md",
        "tools/.DS_Store/subdirectory/content", "tests/nested/._test.py",
    ):
        target = original / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"discarded helper")
    with pytest.raises(RuntimeError, match="AppleDouble/.DS_Store"):
        source_hashes(original)
    destination = tmp_path / "extracted"
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(deploy_archive(original)), mode="r:gz") as archive:
        assert all(not part.startswith("._") and part != ".DS_Store"
                   for member in archive.getmembers() for part in Path(member.name).parts)
        archive.extractall(destination, filter="data")
    assert source_hashes(destination) == {
        relative: hashlib.sha256(value).hexdigest() for relative, value in contents.items()
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="BSD tar copyfile metadata is macOS-specific")
def test_deploy_archive_does_not_synthesize_appledouble_from_extended_attributes(tmp_path):
    (tmp_path / "app").mkdir()
    source = tmp_path / "app/main.py"
    source.write_text("print('source')\n")
    xattr = shutil.which("xattr")
    if xattr is None:
        pytest.skip("macOS xattr command is unavailable")
    result = subprocess.run(
        [xattr, "-w", "com.mediaauto.archive-fixture", "extended metadata", str(source)],
        capture_output=True,
    )
    if result.returncode:
        pytest.skip("temporary filesystem does not support macOS extended attributes")
    with tarfile.open(fileobj=io.BytesIO(deploy_archive(tmp_path)), mode="r:gz") as archive:
        files = [member.name.removeprefix("./") for member in archive.getmembers() if member.isfile()]
        assert files == ["app/main.py"]

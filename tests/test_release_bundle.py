"""The image payload can refresh sources without extracting untrusted paths."""
import importlib.util
import io
import json
from pathlib import Path
import tarfile

import pytest

SPEC = importlib.util.spec_from_file_location("release_bundle", Path(__file__).parents[1] / "tools/release_bundle.py")
assert SPEC and SPEC.loader
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


def source_at(root):
    for name, content in {".dockerignore": "data\n.env", "app/main.py": "print('ok')", "WebFrontend/dist/index.html": "ready",
                          "tools/nas_release.py": "release", "app/.env": "secret",
                          "WebFrontend/node_modules/dependency.js": "ignored",
                          "app/__pycache__/cached.pyc": "ignored"}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def test_bundle_roundtrip_contains_runtime_and_excludes_secrets_and_caches(tmp_path):
    source = source_at(tmp_path / "source")
    template = source / "compose.yaml"
    template.write_text("name: automedia\nservices: {}\n")
    (source / "docker-compose.yml").write_text("private frozen deployment")
    archive, destination = tmp_path / "release.tar.gz", tmp_path / "staging"
    bundle.pack(source, archive)
    bundle.unpack(archive, destination)
    assert (destination / "app/main.py").read_bytes() == (source / "app/main.py").read_bytes()
    assert (destination / "WebFrontend/dist/index.html").read_text() == "ready"
    assert (destination / ".dockerignore").read_text() == "data\n.env"
    assert (destination / "deploy/automedia-runtime.compose.yml").read_bytes() == template.read_bytes()
    assert not (destination / "compose.yaml").exists()
    assert not (destination / "docker-compose.yml").exists()
    assert not (destination / "app/.env").exists()
    assert not (destination / "WebFrontend/node_modules").exists()
    assert not (destination / "app/__pycache__").exists()
    with pytest.raises(FileExistsError):
        bundle.unpack(archive, destination)
    assert (destination / "app/main.py").exists()


@pytest.mark.parametrize("unsafe", ["../outside", "/tmp/outside", "app/../../outside", "app/symlink", "app/hardlink", "app/duplicate", "app/damaged"])
def test_unsafe_payload_leaves_no_extracted_files(tmp_path, unsafe):
    source = source_at(tmp_path / "source")
    archive = tmp_path / "release.tar.gz"
    bundle.pack(source, archive)
    with tarfile.open(archive, "r:gz") as incoming:
        entries = [(member, incoming.extractfile(member).read()) for member in incoming]
    with tarfile.open(archive, "w:gz") as output:
        for member, content in entries:
            if unsafe == "app/damaged" and member.name == bundle.MANIFEST:
                manifest = json.loads(content)
                manifest["app/main.py"] = "0" * 64
                content = json.dumps(manifest).encode()
                member.size = len(content)
            output.addfile(member, io.BytesIO(content))
        if unsafe != "app/damaged":
            item = tarfile.TarInfo("app/main.py" if unsafe == "app/duplicate" else unsafe)
            if unsafe.endswith("symlink"):
                item.type, item.linkname = tarfile.SYMTYPE, "/tmp/target"
            elif unsafe.endswith("hardlink"):
                item.type, item.linkname = tarfile.LNKTYPE, "app/main.py"
            output.addfile(item)
    destination = tmp_path / "staging"
    with pytest.raises(ValueError):
        bundle.unpack(archive, destination)
    assert not destination.exists()
    assert not (tmp_path / "outside").exists()


def test_bundle_rejects_symlink_source_and_missing_runtime(tmp_path):
    source = source_at(tmp_path / "source")
    (source / "app/link").symlink_to(source / "app/main.py")
    with pytest.raises(ValueError, match="symlink"):
        bundle.pack(source, tmp_path / "release.tar.gz")
    (source / "app/link").unlink()
    (source / "app/main.py").unlink()
    with pytest.raises(ValueError, match="incomplete"):
        bundle.pack(source, tmp_path / "release.tar.gz")

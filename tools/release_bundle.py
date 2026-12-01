"""Create and verify the source payload shipped inside a AutoMedia image.

The archive never contains deployment credentials, data or dependency caches.
Extraction is deliberately independent of Docker and application initialization.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile

DIRECTORIES = frozenset({"app", "tools", "deploy", "docs", "tests", "contracts", "WebFrontend"})
FILES = frozenset({"Dockerfile", ".dockerignore", "requirements.txt", "requirements-dev.txt", "README.md", "CLAUDE.md", "pyproject.toml"})
MANIFEST = "release-manifest.json"
MAX_FILES = 10_000
MAX_BYTES = 256 * 1024 * 1024
IGNORED = frozenset({"node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "test-results", "playwright-report", ".DS_Store"})


def allowed(name: str) -> bool:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or str(path) != name or "\\" in name:
        return False
    if name == ".dockerignore":
        return True
    if not path.parts or any(part.startswith(".") or part in IGNORED for part in path.parts):
        return False
    if any(fnmatch.fnmatch(path.name, pattern) for pattern in ("*.pyc", "*.sqlite*", "*.tsbuildinfo")):
        return False
    return name in FILES or (path.parts[0] in DIRECTORIES and len(path.parts) > 1)


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pack(source: Path, archive: Path) -> None:
    source, archive = source.resolve(), archive.resolve()
    if archive.is_relative_to(source):
        raise ValueError("bundle_output_inside_source")
    selected: dict[str, Path] = {}
    total = 0

    def add(path: Path, name: str):
        nonlocal total
        if path.is_symlink():
            raise ValueError("bundle_source_symlink")
        if name not in selected and path.is_file() and allowed(name):
            selected[name] = path
            total += path.stat().st_size
            if len(selected) > MAX_FILES or total > MAX_BYTES:
                raise ValueError("bundle_limit_exceeded")

    def walk(folder: Path):
        if not folder.exists():
            return
        for path in sorted(folder.iterdir()):
            if path.name.startswith(".") or path.name in IGNORED:
                continue
            if path.is_symlink():
                raise ValueError("bundle_source_symlink")
            if path.is_dir():
                walk(path)
            else:
                add(path, path.relative_to(source).as_posix())

    add(source / "compose.yaml", "deploy/automedia-runtime.compose.yml")
    for folder in sorted(DIRECTORIES):
        walk(source / folder)
    for name in sorted(FILES):
        add(source / name, name)
    if not {"app/main.py", "WebFrontend/dist/index.html", "tools/nas_release.py"}.issubset(selected):
        raise ValueError("bundle_runtime_incomplete")
    manifest = {name: digest_file(path) for name, path in selected.items()}
    import io
    with tarfile.open(archive, "w:gz") as output:
        for name, path in selected.items():
            output.add(path, arcname=name, recursive=False)
        content = json.dumps(manifest, sort_keys=True).encode()
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(content)
        info.mode = 0o600
        output.addfile(info, io.BytesIO(content))


def unpack(archive: Path, destination: Path) -> None:
    # A fresh directory prevents archive paths from following existing links.
    destination.mkdir(mode=0o700)
    try:
        with tarfile.open(archive, "r:gz") as source:
            members = []
            names = set()
            size = 0
            for member in source:
                if (not member.isfile() or member.name in names
                        or (member.name != MANIFEST and not allowed(member.name))):
                    raise ValueError("bundle_unsafe_member")
                names.add(member.name)
                members.append(member)
                size += member.size
                if len(members) > MAX_FILES + 1 or size > MAX_BYTES + 4 * 1024 * 1024:
                    raise ValueError("bundle_limit_exceeded")
            if MANIFEST not in names:
                raise ValueError("bundle_manifest_missing")
            manifest_member = source.getmember(MANIFEST)
            if manifest_member.size > 4 * 1024 * 1024:
                raise ValueError("bundle_manifest_oversize")
            manifest_stream = source.extractfile(manifest_member)
            assert manifest_stream is not None
            with manifest_stream:
                manifest = json.load(manifest_stream)
            if not isinstance(manifest, dict) or set(manifest) != names - {MANIFEST}:
                raise ValueError("bundle_manifest_mismatch")
            if not {"app/main.py", "WebFrontend/dist/index.html", "tools/nas_release.py"}.issubset(manifest):
                raise ValueError("bundle_runtime_incomplete")
            for member in members:
                if member.name == MANIFEST:
                    continue
                target = destination / member.name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                incoming = source.extractfile(member)
                assert incoming is not None
                with incoming, target.open("xb") as output:
                    shutil.copyfileobj(incoming, output, length=1024 * 1024)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)
                if digest_file(target) != manifest[member.name]:
                    raise ValueError("bundle_digest_mismatch")
    except BaseException:
        shutil.rmtree(destination)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("pack", "unpack"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    (pack if args.operation == "pack" else unpack)(args.source, args.destination)


if __name__ == "__main__":
    main()

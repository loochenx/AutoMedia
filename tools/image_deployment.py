"""Remove only unchanged release files after an accepted image deployment.

Deployment inputs, bind mounts, unknown files and local edits are retained.
All manifests come from frozen local images, never the mutable update pointer.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
from uuid import uuid4

from release_bundle import DIRECTORIES, FILES, IGNORED, allowed, digest_file, unpack


def release_files(root: Path, protected: list[Path]) -> list[Path]:
    """Never traverse a symlink or enumerate data/private deployment inputs."""
    paths = []

    def visit(path):
        try:
            if path.is_symlink():
                paths.append(path)
            elif path.is_dir() and (path.name in IGNORED or path.name.startswith(".")
                                    or any(path == target or path.is_relative_to(target) for target in protected)):
                paths.append(path)
            elif path.is_dir():
                for child in sorted(path.iterdir()):
                    visit(child)
            elif path.exists():
                paths.append(path)
        except PermissionError:
            paths.append(path)

    for name in sorted(DIRECTORIES | FILES):
        visit(root / name)
    return paths


def clean_files(root: Path, manifests: list[dict], protected: list[Path], *, apply: bool) -> dict:
    """Idempotent, per-file cleanup; no directory tree is recursively deleted."""
    expected: dict[str, set[str]] = {}
    for manifest in manifests:
        for name, digest in manifest.items():
            if not allowed(name) or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
                raise ValueError('cleanup_manifest_invalid')
            expected.setdefault(name, set()).add(digest)
    removed, retained = [], []
    for path in release_files(root, protected):
        name = path.relative_to(root).as_posix()
        try:
            if (path.is_symlink() or not path.is_file() or name not in expected
                    or any(path == target or path.is_relative_to(target) for target in protected)
                    or digest_file(path) not in expected[name]):
                retained.append(name)
                continue
            if apply:
                path.unlink()
            removed.append(name)
        except PermissionError:
            # A local ownership difference must not block an accepted suite.
            retained.append(name)
    if apply:
        # Only empty parents of verified files; unknown content keeps its parent.
        parents = {parent for name in removed for parent in (root / name).parents if parent != root and parent.is_relative_to(root)}
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            try:
                parent.rmdir()
            except OSError:
                pass
    return {'applied': apply, 'removed' if apply else 'removable': removed, 'retained': retained}


def deployment_inputs(owner) -> list[Path]:
    """Render file references without resolving env files or exposing secrets."""
    raw = owner.docker.call('compose', '--project-name', 'mediaauto', '--project-directory', owner.root,
                            '--env-file', owner.root / '.env', '-f', owner.root / 'docker-compose.yml',
                            'config', '--no-env-resolution', '--format', 'json', capture=True, max_bytes=2*1024*1024)
    config = json.loads(raw)
    protected = [owner.root / 'docker-compose.yml', owner.root / '.env', owner.root / 'data']
    for service, value in config['services'].items():
        for mount in value.get('volumes', []):
            if mount.get('type') == 'bind':
                source = Path(mount['source'])
                # The controller's administrative mount is deliberately the
                # entire deployment. Other consumers must protect their inputs.
                if service == 'update-controller' and source == owner.root:
                    continue
                protected.append(source)
        for entry in value.get('env_file', []):
            protected.append(Path(entry if isinstance(entry, str) else entry['path']))
    return [path if path.is_absolute() else owner.root / path for path in protected]


def image_manifest(owner, image: str, directory: Path) -> dict:
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('cleanup_image_not_frozen')
    container = 'mediaauto-source-cleanup-' + uuid4().hex
    archive = directory / 'release.tar.gz'
    created = False
    try:
        owner.docker.call('create', '--name', container, '--network', 'none', '--tmpfs', '/data:size=1m', image)
        created = True
        owner.docker.call('cp', container + ':/opt/mediaauto/release.tar.gz', archive)
        payload = directory / 'payload'
        unpack(archive, payload)
        return {path.relative_to(payload).as_posix(): digest_file(path)
                for path in payload.rglob('*') if path.is_file()}
    finally:
        if created:
            owner.docker.call('rm', container)


def clean_deployment(owner, images: list[str], *, apply: bool) -> dict:
    if not any((owner.root / name).exists() or (owner.root / name).is_symlink() for name in DIRECTORIES | FILES):
        return {'applied': apply, 'removed' if apply else 'removable': [], 'retained': []}
    protected = deployment_inputs(owner)
    manifests = []
    with tempfile.TemporaryDirectory(prefix='source-cleanup-', dir=owner.private) as temporary:
        for index, image in enumerate(dict.fromkeys(images)):
            directory = Path(temporary) / str(index)
            directory.mkdir()
            manifests.append(image_manifest(owner, image, directory))
        return clean_files(owner.root, manifests, protected, apply=apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/vol1/1000/Docker/mediaauto'))
    parser.add_argument('--work', type=Path, default=Path('/vol1/1000/Docker/mediaauto-updates'))
    parser.add_argument('--apply', action='store_true', help='Remove verified files; default only reports')
    args = parser.parse_args()
    from compose_file import recover
    from release_catalog import Catalog, ROLE_SERVICE
    from system_update_controller import Docker, atomic_json
    from suite_update import NAMES
    root, private = args.root.resolve(strict=True), args.work.resolve(strict=True) / 'private'
    owner = SimpleNamespace(root=root, private=private, docker=Docker(root, private / 'controller.log'))
    with ExitStack() as stack:
        for name in ('.compose-repair.lock', '.release.lock'):
            lock = stack.enter_context((root / name).open('a'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recover(root)
        state = json.loads((private / 'state.json').read_bytes())
        if state.get('transaction'):
            raise RuntimeError('update_transaction_active')
        installed = json.loads((private / 'installed-release.json').read_bytes())
        catalog = Catalog.parse(json.dumps(installed['catalog']).encode())
        for role, service in ROLE_SERVICE.items():
            metadata = owner.docker.image(installed['images'][role])
            catalog.validate_image(role, metadata)
            if owner.docker.inspect(NAMES[service])['Image'] != metadata['Id']:
                raise RuntimeError('installed_suite_changed')
        result = clean_deployment(owner, [installed['images']['normal']], apply=args.apply)
        if args.apply:
            atomic_json(private / 'source-cleanup.json', result)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()

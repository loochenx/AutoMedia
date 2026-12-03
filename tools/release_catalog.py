"""Bounded immutable release sets. No application config or credential imports."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import subprocess
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.version import image_version

REPOSITORY = 'ghcr.io/loochenx/automedia'
SUITE = ('automedia', 'drivemby-size-relay', 'update-controller')
ROLES = ('normal', 'hold')
LEGACY_ROLES = {2: {*ROLES, 'relay', 'updater'}, 3: {*ROLES, 'relay'}}
PROTOCOL = 4
PROTOCOL_ROLES = {**LEGACY_ROLES, PROTOCOL: set(ROLES)}
ROLE_SERVICE = {'normal': 'automedia', 'relay': 'drivemby-size-relay', 'updater': 'update-controller'}
IMAGE_ID = re.compile(r'sha256:[a-f0-9]{64}')


@dataclass(frozen=True)
class Catalog:
    revision: str
    images: dict[str, str]
    protocol: int = PROTOCOL

    @classmethod
    def parse(cls, raw: bytes) -> Catalog:
        if len(raw) > 65536:
            raise ValueError('catalog_oversize')
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {'schema', 'revision', 'protocol', 'images'}
                or type(value['schema']) is not int or value['schema'] != 1 or type(value['protocol']) is not int or value['protocol'] not in PROTOCOL_ROLES
                or not isinstance(value['revision'], str) or not re.fullmatch(r'[a-f0-9]{40}', value['revision'])
                or not isinstance(value['images'], dict) or set(value['images']) != PROTOCOL_ROLES[value['protocol']]):
            raise ValueError('catalog_contract_invalid')
        for reference in value['images'].values():
            if not isinstance(reference, str) or not re.fullmatch(re.escape(REPOSITORY) + r'@sha256:[a-f0-9]{64}', reference):
                raise ValueError('catalog_image_not_allowed')
        return cls(value['revision'], value['images'], value['protocol'])

    def payload(self) -> dict:
        return {'schema': 1, 'revision': self.revision, 'protocol': self.protocol, 'images': self.images}

    def validate_image(self, role: str, metadata: dict) -> None:
        config = metadata['Config']
        labels = config.get('Labels') or {}
        if (not IMAGE_ID.fullmatch(metadata['Id']) or labels.get('org.opencontainers.image.revision') != self.revision
                or labels.get('io.automedia.role') != role or metadata.get('Os') != 'linux'
                or metadata.get('Architecture') != 'amd64'):
            raise ValueError('release_image_contract_invalid')
        entry = config.get('Entrypoint') or []
        if role == 'relay' and entry != ['/usr/local/sbin/automedia-relay-init.sh', 'python', '-m', 'app.services.drivemby_size_relay']:
            raise ValueError('release_relay_entrypoint_invalid')
        if role == 'updater' and entry != ['python', '/controller/system_update_controller.py']:
            raise ValueError('release_updater_entrypoint_invalid')


def catalog_source(channel: str) -> str:
    tag = {'stable': 'release-latest', 'beta': 'release-beta'}[channel]
    source = os.environ.get('AUTOMEDIA_RELEASE_CATALOG') or f'{REPOSITORY}:{tag}'
    if not re.fullmatch(re.escape(REPOSITORY) + r':(?:release-latest|release-beta|release-(?:beta-)?[a-f0-9]{40})', source):
        raise ValueError('release_catalog_source_invalid')
    return source


def load_catalog(docker, *, pull: bool, channel: str = 'stable') -> Catalog:
    source = catalog_source(channel)
    if pull:
        docker.call('pull', source)
    metadata = docker.image(source)
    if (metadata['Config'].get('Labels') or {}).get('io.automedia.role') != 'catalog':
        raise ValueError('release_catalog_role_invalid')
    # Never start this scratch image; cp returns only the bounded catalog file.
    name = 'automedia-release-catalog-' + uuid4().hex
    try:
        docker.call('create', '--name', name, '--label', 'automedia.catalog=1', '--network', 'none',
                    '--entrypoint', '/not-executed', metadata['Id'])
        raw = docker.call('cp', name + ':/release-set.json', '-', capture=True, max_bytes=131072)
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            members = archive.getmembers()
            if len(members) != 1 or not members[0].isfile() or members[0].size > 65536:
                raise ValueError('catalog_file_invalid')
            stream = archive.extractfile(members[0])
            assert stream is not None
            result = Catalog.parse(stream.read(65537))
        if (metadata['Config'].get('Labels') or {}).get('org.opencontainers.image.revision') != result.revision:
            raise ValueError('catalog_revision_mismatch')
        return result
    finally:
        docker.call('rm', name)


def freeze_images(docker, catalog: Catalog, *, pull: bool = True) -> dict:
    # Only downloads overlap. Validation and acceptance remain ordered and run
    # after every pull has finished; no worker changes controller state.
    def ensure_local(reference):
        try:
            docker.image(reference)
        except subprocess.CalledProcessError:
            docker.call('pull', reference)

    if pull:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='release-pull') as pool:
            downloads = [pool.submit(ensure_local, reference)
                         for reference in catalog.images.values()]
            for download in downloads:
                download.result()
    frozen = {}
    versions = set()
    for role, reference in catalog.images.items():
        metadata = docker.image(reference)
        catalog.validate_image(role, metadata)
        raw_version = (metadata['Config'].get('Labels') or {}).get('org.opencontainers.image.version')
        version = image_version(metadata)
        if raw_version is not None and version is None:
            raise ValueError('release_image_version_invalid')
        versions.add(version)
        frozen[role] = metadata['Id']
    # Existing pre-version catalogs stay readable during a rolling upgrade.
    # A versioned suite must label every role with the same release number.
    if len(versions) != 1:
        raise ValueError('release_image_version_mismatch')
    from nas_release import validate_image_role
    validate_image_role(docker.image(frozen['normal']), hold=False)
    validate_image_role(docker.image(frozen['hold']), hold=True)
    return frozen


def catalog_name(batch: Path) -> str:
    return 'automedia-update-executor-' + hashlib.sha256(str(batch).encode()).hexdigest()[:24]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    for role in ROLES:
        parser.add_argument('--' + role, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    value = {'schema': 1, 'protocol': PROTOCOL, 'revision': args.revision,
             'images': {role: REPOSITORY + '@' + getattr(args, role) for role in ROLES}}
    catalog = Catalog.parse(json.dumps(value).encode())
    args.output.write_text(json.dumps(catalog.payload(), sort_keys=True))


if __name__ == '__main__':
    main()

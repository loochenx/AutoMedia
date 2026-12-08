"""Bounded immutable release sets. No application config or credential imports."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re


REPOSITORY = 'ghcr.io/loochenx/automedia'
DOCKER_HUB_REPOSITORY = 'docker.io/loochenx/automedia'
REPOSITORIES = (REPOSITORY, DOCKER_HUB_REPOSITORY)
ROLES = ('normal', 'hold')
PROTOCOL = 4


@dataclass(frozen=True)
class Catalog:
    revision: str
    images: dict[str, str]
    protocol: int = PROTOCOL

    @classmethod
    def parse(cls, raw: bytes, *, repository: str | None = None) -> Catalog:
        if len(raw) > 65536:
            raise ValueError('catalog_oversize')
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {'schema', 'revision', 'protocol', 'images'}
                or type(value['schema']) is not int or value['schema'] != 1
                or type(value['protocol']) is not int or value['protocol'] != PROTOCOL
                or not isinstance(value['revision'], str) or not re.fullmatch(r'[a-f0-9]{40}', value['revision'])
                or not isinstance(value['images'], dict) or set(value['images']) != set(ROLES)):
            raise ValueError('catalog_contract_invalid')
        images = value['images']
        normal = images['normal']
        source = normal.split('@', 1)[0] if isinstance(normal, str) else None
        if source not in REPOSITORIES or (repository is not None and source != repository):
            raise ValueError('catalog_image_not_allowed')
        for reference in images.values():
            if not isinstance(reference, str) or not re.fullmatch(re.escape(source) + r'@sha256:[a-f0-9]{64}', reference):
                raise ValueError('catalog_image_not_allowed')
        return cls(value['revision'], images, value['protocol'])

    def payload(self) -> dict:
        return {'schema': 1, 'revision': self.revision, 'protocol': self.protocol, 'images': self.images}


def release_repository(channel: str = 'stable') -> str:
    repository = os.environ.get('AUTOMEDIA_RELEASE_REPOSITORY', REPOSITORY)
    if repository not in REPOSITORIES:
        raise ValueError('release_repository_invalid')
    return REPOSITORY if channel == 'beta' else repository


def catalog_source(channel: str) -> str:
    tag = {'stable': 'release-latest', 'beta': 'release-beta'}[channel]
    repository = release_repository(channel)
    source = os.environ.get('AUTOMEDIA_RELEASE_CATALOG') or f'{repository}:{tag}'
    if not re.fullmatch(re.escape(repository) + r':(?:release-latest|release-beta|release-(?:beta-)?[a-f0-9]{40})', source):
        raise ValueError('release_catalog_source_invalid')
    return source


def runtime_catalog_tag(channel: str, runtime: str) -> str:
    if channel not in ('stable', 'beta') or not re.fullmatch(r'[a-f0-9]{64}', runtime):
        raise ValueError('runtime_catalog_tag_invalid')
    return f'release-runtime-{channel}-{runtime}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', choices=REPOSITORIES, default=REPOSITORY)
    parser.add_argument('--revision', required=True)
    for role in ROLES:
        parser.add_argument('--' + role, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    value = {'schema': 1, 'protocol': PROTOCOL, 'revision': args.revision,
             'images': {role: args.repository + '@' + getattr(args, role) for role in ROLES}}
    catalog = Catalog.parse(json.dumps(value).encode())
    args.output.write_text(json.dumps(catalog.payload(), sort_keys=True))


if __name__ == '__main__':
    main()

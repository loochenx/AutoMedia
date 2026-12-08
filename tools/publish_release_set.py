"""Assemble a release only from existing immutable image digests on CI."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from code_package import validate
from release_catalog import Catalog, PROTOCOL, REPOSITORY, runtime_catalog_tag


def resolve(reference):
    raw = subprocess.check_output(['docker', 'buildx', 'imagetools', 'inspect', reference], text=True)
    found = re.search(r'^Digest:\s+(sha256:[a-f0-9]{64})\s*$', raw, re.MULTILINE)
    if not found:
        raise ValueError('published_digest_missing')
    return REPOSITORY + '@' + found[1]


def compatibility_tag(record_path, revision, version):
    record = validate(json.loads(Path(record_path).read_bytes()))
    if record['revision'] != revision or record['version'] != version:
        raise ValueError('published_code_release_mismatch')
    channel = 'beta' if '-beta.' in version else 'stable'
    return runtime_catalog_tag(channel, record['runtime'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--beta', action='store_true')
    args = parser.parse_args()
    namespace = 'beta-' if args.beta else ''
    images = {role: resolve(REPOSITORY + ':' + namespace + prefix + '-' + args.revision)
              for role, prefix in [('normal', 'sha'), ('hold', 'hold')]}
    catalog = Catalog.parse(json.dumps({'schema': 1, 'protocol': PROTOCOL, 'revision': args.revision, 'images': images}).encode())
    args.output.write_text(json.dumps(catalog.payload(), sort_keys=True))


if __name__ == '__main__':
    main()

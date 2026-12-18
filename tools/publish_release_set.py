"""Assemble a release only from existing immutable image digests on CI."""
import argparse
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import tarfile

from code_package import validate
from release_catalog import Catalog, PROTOCOL, REPOSITORY, runtime_catalog_tag


def resolve(reference):
    if reference.rsplit(':', 1)[0] != REPOSITORY:
        raise ValueError('release_repository_invalid')
    raw = subprocess.check_output(['docker', 'buildx', 'imagetools', 'inspect', reference], text=True)
    found = re.search(r'^Digest:\s+(sha256:[a-f0-9]{64})\s*$', raw, re.MULTILINE)
    if not found:
        raise ValueError('published_digest_missing')
    return REPOSITORY + '@' + found[1]


def compatibility_tag(record_path, revision, version):
    record = validate(json.loads(Path(record_path).read_bytes()))
    if record['revision'] != revision or record['version'] != version or '-beta.' in version:
        raise ValueError('published_code_release_mismatch')
    return runtime_catalog_tag(record['runtime'])


def _version_number(version):
    if not re.fullmatch(r'v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)', version):
        raise ValueError('stable_release_version_invalid')
    return tuple(int(part) for part in version[1:].split('.'))


def _published_release(tag):
    reference = f'{REPOSITORY}:{tag}'
    probe = Path(__file__).with_name('registry_tag_exists.sh')
    if subprocess.check_output([probe, reference], text=True).strip() == 'false':
        return None
    subprocess.run(['docker', 'pull', reference], check=True)
    labels = json.loads(subprocess.check_output(
        ['docker', 'image', 'inspect', '--format', '{{json .Config.Labels}}', reference],
    ))
    revision = labels['org.opencontainers.image.revision']
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('published_release_revision_invalid')
    if tag == 'latest':
        return _version_number(labels['org.opencontainers.image.version']), revision

    if labels.get('io.automedia.role') != 'catalog':
        raise ValueError('published_pointer_not_catalog')
    container = subprocess.check_output(
        ['docker', 'create', '--network', 'none', '--entrypoint', '/not-executed', reference], text=True,
    ).strip()
    try:
        archive = subprocess.check_output(['docker', 'cp', f'{container}:/code-release.json', '-'])
        with tarfile.open(fileobj=BytesIO(archive)) as data:
            entry = data.getmember('code-release.json')
            if not entry.isfile() or entry.size > 4096:
                raise ValueError('published_code_release_invalid')
            record = validate(json.load(data.extractfile(entry)))
    finally:
        subprocess.run(['docker', 'rm', container], check=True)
    if record['revision'] != revision or (
        tag != 'release-latest' and tag != runtime_catalog_tag(record['runtime'])
    ):
        raise ValueError('published_pointer_mismatch')
    return _version_number(record['version']), revision


def publish_pointers(version, revision, normal_digest, catalog_digest, runtime_tag):
    """Promote one accepted set while holding the serialized Actions publish job."""
    number = _version_number(version)

    def tag(digest, *names):
        # A single manifest must not be wrapped in a new index: the public
        # pointer is required to name the exact digest verified by the gate.
        command = ['docker', 'buildx', 'imagetools', 'create', '--prefer-index=false']
        for name in names:
            command.extend(['--tag', f'{REPOSITORY}:{name}'])
        subprocess.run([*command, digest], check=True)

    current = {name: _published_release(name) for name in ('latest', 'release-latest', runtime_tag)}
    if any(value and value[0] == number and value[1] != revision for value in current.values()):
        raise ValueError('published_pointer_version_conflict')

    # The immutable version belongs to this successful release even if a newer one finished first.
    tag(normal_digest, version)
    compatible = current[runtime_tag]
    if compatible is None or compatible[0] <= number:
        tag(catalog_digest, runtime_tag)
    if all(current[name] is None or current[name][0] <= number for name in ('latest', 'release-latest')):
        tag(normal_digest, 'latest')
        tag(catalog_digest, 'release-latest')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    images = {role: resolve(REPOSITORY + ':' + prefix + '-' + args.revision)
              for role, prefix in [('normal', 'sha'), ('hold', 'hold')]}
    catalog = Catalog.parse(json.dumps({'schema': 1, 'protocol': PROTOCOL, 'revision': args.revision, 'images': images}).encode())
    args.output.write_text(json.dumps(catalog.payload(), sort_keys=True))


if __name__ == '__main__':
    main()

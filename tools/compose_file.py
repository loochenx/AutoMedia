"""One durable Compose entry point, including crash-safe runtime projections.

Callers hold the project release lock. The second lock fences the short-lived
projection itself, including a controller started before its parent returns.
Only the canonical file is ever passed to `compose up`; recovery restores its
original bytes before a release verifies its deployment fingerprint.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat

HEADER = '# AutoMedia managed runtime Compose\n'
MAX_BYTES = 2 * 1024 * 1024


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def regular(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise RuntimeError('compose_input_unsafe')
    return path.read_bytes()


def load(raw: bytes) -> dict:
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in resolvers
              if tag not in {'tag:yaml.org,2002:bool', 'tag:yaml.org,2002:timestamp'}]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    Loader.add_implicit_resolver('tag:yaml.org,2002:bool', re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$'), list('tTfF'))

    def mapping(loader, node):
        loader.flatten_mapping(node)
        result = {}
        for key, value in node.value:
            name = loader.construct_object(key)
            if not isinstance(name, str) or name in result:
                raise ValueError('compose_duplicate_or_invalid_key')
            result[name] = loader.construct_object(value)
        return result

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    if len(raw) > MAX_BYTES:
        raise ValueError('compose_input_oversize')
    try:
        value = yaml.load(raw, Loader=Loader)
    except yaml.YAMLError:
        raise ValueError('compose_yaml_invalid') from None
    # Reject recursive aliases, non-JSON scalar types and non-finite numbers.
    value = json.loads(json.dumps(value, allow_nan=False))
    if not isinstance(value, dict) or not isinstance(value.get('services'), dict):
        raise ValueError('compose_services_missing')
    return value


def dump(value: dict) -> bytes:
    import yaml
    raw = (HEADER + yaml.safe_dump(value, allow_unicode=True, sort_keys=False, width=4096)).encode()
    if load(raw) != value:
        raise ValueError('compose_yaml_roundtrip_failed')
    return raw


def atomic(path: Path, raw: bytes) -> None:
    temporary = path.with_name('.automedia-compose-' + path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise RuntimeError('compose_temporary_unsafe')
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        sync(path.parent)
    finally:
        if fd != -1:
            os.close(fd)
        # Unsafe foreign files are never removed by the error path.
        if fd == -1:
            temporary.unlink(missing_ok=True)


def sync(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(root: Path):
    fd = os.open(root / '.compose-file.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as lock:
        if os.fstat(lock.fileno()).st_nlink != 1:
            raise RuntimeError('compose_lock_unsafe')
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def recover_locked(root: Path) -> None:
    folder = root / '.compose-operation'
    if folder.is_symlink():
        raise RuntimeError('compose_journal_unsafe')
    if not folder.exists():
        return
    if not folder.is_dir():
        raise RuntimeError('compose_journal_unsafe')
    names = {'before', 'active', 'journal.json'}
    names |= {'.automedia-compose-' + name + '.tmp' for name in names}
    if set(p.name for p in folder.iterdir()) - names:
        raise RuntimeError('compose_journal_unexpected_file')
    journal = folder / 'journal.json'
    if journal.exists():
        value = json.loads(regular(journal))
        before, active = regular(folder / 'before'), regular(folder / 'active')
        if value != {'schema': 1, 'before': digest(before), 'active': digest(active)}:
            raise RuntimeError('compose_journal_invalid')
        current = regular(root / 'docker-compose.yml')
        if current not in (before, active):
            raise RuntimeError('compose_changed_outside_transaction')
        if current == active:
            atomic(root / 'docker-compose.yml', before)
        temporary = root / '.automedia-compose-docker-compose.yml.tmp'
        if temporary.exists():
            regular(temporary)
            temporary.unlink()
    # With no durable journal the live file has never been changed.
    shutil.rmtree(folder)
    sync(root)


def recover(root: Path) -> None:
    with locked(root):
        recover_locked(root)


@contextmanager
def projection(root: Path, override: Path):
    with locked(root):
        recover_locked(root)
        target = root / 'docker-compose.yml'
        before = regular(target)
        value = load(before)
        change = load(regular(override))
        if set(change) != {'services'}:
            raise ValueError('compose_override_fields_invalid')
        active = copy.deepcopy(value)
        for name, properties in change['services'].items():
            if (name not in value['services'] or not isinstance(properties, dict)
                    or set(properties) - {'image', 'pull_policy', 'command'}):
                raise ValueError('compose_override_fields_invalid')
            if properties.get('pull_policy', 'never') != 'never':
                raise ValueError('compose_override_pull_policy_invalid')
            if 'image' in properties and (not isinstance(properties['image'], str)
                    or not properties['image'] or len(properties['image']) > 512
                    or any(c.isspace() for c in properties['image']) or properties['image'].startswith('-')):
                raise ValueError('compose_override_image_invalid')
            if 'command' in properties and (not isinstance(properties['command'], list)
                    or len(properties['command']) > 40
                    or any(not isinstance(c, str) or len(c) > 2048 for c in properties['command'])):
                raise ValueError('compose_override_command_invalid')
            active['services'][name].update(properties)
        projected = dump(active)
        folder = root / '.compose-operation'
        folder.mkdir(mode=0o700)
        atomic(folder / 'before', before)
        atomic(folder / 'active', projected)
        atomic(folder / 'journal.json', json.dumps({'schema': 1, 'before': digest(before), 'active': digest(projected)}).encode())
        try:
            atomic(target, projected)
            yield
        finally:
            recover_locked(root)

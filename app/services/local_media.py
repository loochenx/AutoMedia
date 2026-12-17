"""Bound local STRM/NFO maintenance with durable crash recovery."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from app.services.strm import atomic_write_bytes, atomic_write_text
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader
from app.services.filesystem_catalog.store import CatalogStore
from app.services.local_mutations import LocalMutationCoordinator, UNSPECIFIED, local_write_transaction


def unlink_bound_file(path: Path, *, root: Path, binding: dict | None = None) -> bool:
    """Unlink a regular sidecar through its parent descriptor without reading it."""
    ref = path.absolute().relative_to(root.absolute()).as_posix()
    with RootReader(root.absolute()) as reader:
        if binding is not None:
            verify_binding(reader, binding)
        value = reader.file_fingerprint(ref)
        if value is None:
            return False
        reader.unlink_unchanged(ref, FileRead(
            b"", value["size"], value["mtime_ns"], value["device"], value["inode"], value["ctime_ns"],
        ))
    return True


class LocalMediaWrites:
    """One immutable root snapshot per operation/job, never re-resolved on finish."""

    def __init__(self, conn: sqlite3.Connection, config: Any, *, root: dict | None = None,
                 owner_id: str | None = None):
        self.conn = conn
        self.config = config
        self.owner_id = owner_id
        policy = dict(getattr(config, 'inventory', {}) or {})
        if root is None and policy.get('source') == 'filesystem':
            root = CatalogStore(conn).root(policy['rootId'])
            if root['path'] != config.localMediaRoot or root['binding_version'] != policy['bindingVersion']:
                raise ValueError('媒体目录绑定已变化')
        self.root = dict(root) if root is not None else None
        self.root_id = self.root['id'] if self.root else None
        self.coordinator = LocalMutationCoordinator(conn, self.root, owner_id=owner_id) if self.root else None

    def invalidate(self) -> None:
        if self.root is None:
            return
        assert self.coordinator is not None
        self.coordinator._verify_database()
        with RootReader(Path(self.root['path'])) as reader:
            verify_binding(reader, self.root)
        with local_write_transaction(self.conn):
            self.coordinator._verify_database()
            CatalogStore(self.conn).invalidate(self.root['id'])

    def write_text(self, path: Path, content: str, *, expected: FileRead | None | object = UNSPECIFIED,
                   authorize: Callable[[str], None] | None = None) -> None:
        if path.suffix.lower() not in {'.strm', '.nfo'} or self.coordinator is None:
            if authorize is not None:
                raise CatalogReadError('guarded_write_requires_catalog_binding')
            atomic_write_text(path, content)
            return
        assert self.root is not None
        payload = content.encode('utf-8')
        intent = self.coordinator.prepare(path, 'write', payload=payload, expected=expected)
        try:
            # The intent is already durable. Hold the DB lock across the final
            # policy check and bounded local write so a concurrent pause wins
            # before the write or waits until after it, never between them.
            with local_write_transaction(self.conn) if authorize else nullcontext():
                self.coordinator._verify_database()
                if authorize:
                    authorize(intent['id'])
                with RootReader(Path(self.root['path'])) as reader:
                    verify_binding(reader, self.root)
                    reader.write_bytes(intent['path'], payload, json.loads(intent['before_json']))
        finally:
            try:
                self.coordinator.settle(intent)
            finally:
                self.coordinator.release(intent['id'])

    def write_artwork(self, path: Path, payload: bytes) -> None:
        """Bind artwork I/O without creating inventory changes for images."""
        if self.root is None or self.coordinator is None:
            atomic_write_bytes(path, payload)
            return
        self.coordinator._verify_database()
        ref = path.absolute().relative_to(Path(self.root['path'])).as_posix()
        with RootReader(Path(self.root['path'])) as reader:
            verify_binding(reader, self.root)
            reader.write_bytes(ref, payload, reader.file_fingerprint(ref))

    def remove_artwork(self, path: Path) -> bool:
        """Remove bound artwork without manufacturing an inventory mutation."""
        if self.root is None or self.coordinator is None:
            return unlink_bound_file(path, root=path.absolute().parent)
        self.coordinator._verify_database()
        return unlink_bound_file(path, root=Path(self.root['path']), binding=self.root)

    def remove(self, path: Path, *, expected: FileRead | None = None) -> None:
        if self.coordinator is None:
            root = path.absolute().parent
            with RootReader(root) as reader:
                if reader.exists(path.name):
                    reader.unlink_unchanged(path.name, expected or reader.read(path.name, 4 * 1024 * 1024))
            return
        assert self.root is not None
        intent = self.coordinator.prepare(path, 'delete', expected=expected if expected is not None else UNSPECIFIED)
        try:
            before = json.loads(intent['before_json'])
            if before is not None:
                self.coordinator._verify_database()
                with RootReader(Path(self.root['path'])) as reader:
                    verify_binding(reader, self.root)
                    current = reader.read(intent['path'], 4 * 1024 * 1024)
                    # prepare's predecessor is authoritative even without an explicit caller fingerprint.
                    if (current.device, current.inode, current.size, current.mtime_ns, current.ctime_ns) != tuple(
                            before[k] for k in ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns')):
                        raise ValueError('file_changed_before_delete')
                    reader.unlink_unchanged(intent['path'], current)
        finally:
            try:
                self.coordinator.settle(intent)
            finally:
                self.coordinator.release(intent['id'])

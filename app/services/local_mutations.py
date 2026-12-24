"""Crash-safe local sidecar maintenance; recovery observes and never replays I/O.

Each execution owner supplies an idle connection. Runtime sessions plus the
process-wide registry prevent recovery from concluding an active writer's work.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator
from uuid import uuid4

from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader
from app.services.filesystem_catalog.store import CatalogStore

SESSION_ID = str(uuid4())
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.RLock()
MAX_LOCAL_BYTES = 4 * 1024 * 1024
UNSPECIFIED = object()
_BINDING = ('id', 'path', 'binding_version', 'marker_sha256', 'inode')


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def local_write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        raise RuntimeError('local_mutation_requires_idle_connection')
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _fingerprint(value: FileRead | None) -> dict | None:
    if value is None:
        return None
    return {'sha256': hashlib.sha256(value.data).hexdigest(), 'size': value.size,
            'device': value.device, 'inode': value.inode,
            'mtime_ns': value.mtime_ns, 'ctime_ns': value.ctime_ns}


def _durable_fingerprint(value: dict | None) -> dict | None:
    """Compare persisted crash-recovery fingerprints without dynamic st_dev."""
    if value is None:
        return None
    return {key: item for key, item in value.items() if key != 'device'}


def _read_optional(reader: RootReader, ref: str) -> FileRead | None:
    if not reader.exists(ref):
        return None
    return reader.read(ref, MAX_LOCAL_BYTES)


def local_changes(conn: sqlite3.Connection, root_id: str) -> dict:
    # One statement gives counts and bounded conflict details the same snapshot.
    # Both subqueries seek root/state indexes; completed history is not scanned.
    try:
        row = conn.execute("""SELECT
            (SELECT COUNT(*) FROM local_mutation_intent
                WHERE root_id=? AND state='prepared') AS pending_count,
            (SELECT json_group_array(json_object(
                'id',id,'relativePath',path,'operation',operation,
                'errorCode',error_code,'updatedAt',updated_at))
             FROM (SELECT id,path,operation,error_code,updated_at
                 FROM local_mutation_intent WHERE root_id=? AND state='conflict'
                 ORDER BY updated_at DESC,id DESC LIMIT 20)) AS conflicts_json""",
            (root_id, root_id),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        # Older diagnostic-only schemas have no journal. Runtime startup always
        # applies v87; preserve that compatibility without a schema query/root.
        if str(exc) != 'no such table: local_mutation_intent':
            raise
        return {'pendingCount': 0, 'recentConflicts': []}
    return {'pendingCount': row[0], 'recentConflicts': json.loads(row[1])}


class LocalMutationCoordinator:
    def __init__(self, conn: sqlite3.Connection, root: dict, *, owner_id: str | None = None):
        self.conn = conn
        self.root = {field: root[field] for field in _BINDING}
        self._device = int(root.get('device', 0))
        self.owner_id = owner_id

    def _verify_database(self) -> None:
        current = CatalogStore(self.conn).root(self.root['id'])
        if any(current[field] != self.root[field] for field in _BINDING):
            raise CatalogReadError('root_binding_changed')

    def relative(self, path: Path) -> str:
        relative = path.absolute().relative_to(Path(self.root['path'])).as_posix()
        ref = PurePosixPath(relative)
        if ('..' in ref.parts or str(ref) != relative or '\\' in relative
                or '\x00' in relative or ref.suffix.lower() not in {'.strm', '.nfo'}):
            raise CatalogReadError('file_path_unsafe')
        return relative

    def prepare(self, path: Path, operation: str, *, payload: bytes | None = None,
                expected: FileRead | None | object = UNSPECIFIED) -> dict:
        if operation not in {'write', 'delete'} or (operation == 'write' and payload is None):
            raise ValueError('local_mutation_invalid_operation')
        if payload is not None and len(payload) > MAX_LOCAL_BYTES:
            raise CatalogReadError('file_too_large')
        ref = self.relative(path)
        with RootReader(Path(self.root['path'])) as reader:
            verify_binding(reader, self.root)
            before = _read_optional(reader, ref)
            if expected is not UNSPECIFIED and _fingerprint(before) != _fingerprint(
                    expected if isinstance(expected, FileRead) else None):
                raise CatalogReadError('file_changed_before_mutation')
        identifier, stamp = str(uuid4()), _stamp()
        with _ACTIVE_LOCK:
            _ACTIVE.add(identifier)
            try:
                with local_write_transaction(self.conn):
                    self._verify_database()
                    if has_table(self.conn, 'artifact_write_intent') and self.conn.execute(
                            "SELECT 1 FROM artifact_write_intent WHERE root_id=? AND path=? AND state='prepared'",
                            (self.root['id'], ref)).fetchone():
                        raise CatalogReadError('local_mutation_path_busy')
                    if self.conn.execute("SELECT 1 FROM local_mutation_intent WHERE root_id=? AND path=? AND state='prepared'",
                                         (self.root['id'], ref)).fetchone():
                        raise CatalogReadError('local_mutation_path_busy')
                    asset = self.conn.execute('SELECT current_version_id FROM media_asset WHERE root_id=? AND path=?',
                                              (self.root['id'], ref)).fetchone()
                    sequence = CatalogStore(self.conn).invalidate(self.root['id'])
                    self.conn.execute("""INSERT INTO local_mutation_intent
                        (id,root_id,root_path,binding_version,marker_sha256,device,inode,path,operation,
                        before_json,expected_sha256,expected_size,base_version_id,owner_id,owner_session,
                        prepared_change_seq,state,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'prepared',?,?)""",
                        (identifier, self.root['id'], self.root['path'], self.root['binding_version'],
                         self.root['marker_sha256'], self._device, self.root['inode'], ref, operation,
                         json.dumps(_fingerprint(before), sort_keys=True),
                         hashlib.sha256(payload).hexdigest() if payload is not None else None,
                         len(payload) if payload is not None else None,
                         asset[0] if asset else None, self.owner_id, SESSION_ID, sequence, stamp, stamp))
            except BaseException:
                _ACTIVE.discard(identifier)
                raise
        return dict(self.conn.execute('SELECT * FROM local_mutation_intent WHERE id=?', (identifier,)).fetchone())

    def release(self, intent_id: str) -> None:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(intent_id)

    def settle(self, intent: dict) -> str:
        """Determine the outcome using bound disk facts, never perform the mutation."""
        error = None
        try:
            self._verify_database()
            with RootReader(Path(self.root['path'])) as reader:
                verify_binding(reader, self.root)
                current = _fingerprint(_read_optional(reader, intent['path']))
            before = json.loads(intent['before_json'])
            if intent['operation'] == 'write' and current is not None and (
                    current['sha256'], current['size']) == (intent['expected_sha256'], intent['expected_size']):
                state = 'applied'
            elif intent['operation'] == 'delete' and current is None and before is not None:
                state = 'applied'
            elif _durable_fingerprint(current) == _durable_fingerprint(before):
                state = 'no_change'
            else:
                state, error = 'conflict', 'local_mutation_file_changed'
        except CatalogReadError as exc:
            if exc.reason in {'root_unavailable', 'file_unavailable', 'directory_unavailable'}:
                return 'prepared'
            state, error = 'conflict', exc.reason
        with local_write_transaction(self.conn):
            root_matches = True
            try:
                self._verify_database()
            except CatalogReadError:
                root_matches = False
                state, error = 'conflict', 'root_binding_changed'
            changed = self.conn.execute("""UPDATE local_mutation_intent SET state=?,error_code=?,updated_at=?
                WHERE id=? AND state='prepared'""", (state, error, _stamp(), intent['id']))
            if changed.rowcount and root_matches:
                CatalogStore(self.conn).invalidate(self.root['id'])
                if state == 'applied' and intent['operation'] == 'delete' and intent['path'].lower().endswith('.strm'):
                    self.conn.execute("""UPDATE media_asset SET state='missing_confirmed',
                        missing_since=COALESCE(missing_since,?),missing_count=MAX(missing_count,1)
                        WHERE root_id=? AND path=? AND current_version_id=?
                        AND EXISTS (SELECT 1 FROM asset_version v WHERE v.id=media_asset.current_version_id
                            AND json_extract(v.observation_json,'$.sha256')=?)""",
                        (_stamp(), self.root['id'], intent['path'], intent['base_version_id'],
                         json.loads(intent['before_json'])['sha256']))
        return state


def _owner_has_live_lease(conn: sqlite3.Connection, intent: dict) -> bool:
    owner = intent.get('owner_id')
    if not owner:
        return False
    now = _stamp()
    if has_table(conn,"wash_member") and "lease_until" in {r[1] for r in conn.execute("PRAGMA table_info(wash_member)")}:
        if conn.execute("""SELECT 1 FROM wash_member WHERE legacy_item_id=? AND state='running'
            AND lease_token IS NOT NULL AND lease_until>?""",(owner,now)).fetchone():
            return True
    for table in ('job_run', 'pipeline_task'):
        if has_table(conn, table):
            row = conn.execute(f"SELECT state,lease_until FROM {table} WHERE id=?", (owner,)).fetchone()
            if row and row['state'] not in {'succeeded', 'failed', 'cancelled', 'completed', 'adopted'}:
                if row['lease_until'] and row['lease_until'] > now:
                    return True
    return False


def recover_local_mutations(conn: sqlite3.Connection, *, startup: bool = False,
                            root_id: str | None = None) -> dict:
    """Recover orphan intents. Startup runs before exposing write entrypoints."""
    del startup
    if not has_table(conn, 'local_mutation_intent'):
        return {'checked': 0, 'pending': 0}
    scope, scope_params = (' AND root_id=?', (root_id,)) if root_id else ('', ())
    checked, pending = 0, 0
    cursor: tuple[str, str] | None = None
    while True:
        after, params = ('', scope_params) if cursor is None else (
            ' AND (created_at>? OR (created_at=? AND id>?))',
            (*scope_params, cursor[0], cursor[0], cursor[1]))
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM local_mutation_intent WHERE state='prepared'" + scope + after
            + ' ORDER BY created_at,id LIMIT 1000', params)]
        if not rows:
            break
        for intent in rows:
            with _ACTIVE_LOCK:
                if intent['id'] in _ACTIVE or _owner_has_live_lease(conn, intent):
                    continue
                _ACTIVE.add(intent['id'])
            root = {'id': intent['root_id'], 'path': intent['root_path'],
                    **{field: intent[field] for field in ('binding_version', 'marker_sha256', 'device', 'inode')}}
            coordinator = LocalMutationCoordinator(conn, root)
            try:
                pending += coordinator.settle(intent) == 'prepared'
                checked += 1
            finally:
                coordinator.release(intent['id'])
        cursor = rows[-1]['created_at'], rows[-1]['id']
    return {'checked': checked, 'pending': pending}

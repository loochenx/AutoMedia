"""Recoverable STRM delivery without provider or presentation side effects.

The public steps deliberately expose the filesystem/database boundary:

1. :meth:`prepare` durably reserves one root-relative path.
2. :meth:`publish_file` performs only descriptor-relative filesystem I/O.
3. :meth:`commit` records every business fact in one SQLite transaction.

A restart between any two steps reuses the intent and calls
:meth:`recover_file`; it never repeats a 115 operation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.contracts.asset_delivery import (
    DeliveryIntent,
    DeliveryRequest,
    FileVerification,
    OrganizerFileProof,
    OrganizerProof,
)
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.strm_video_sizes import parse_video_pointer


MAX_STRM_BYTES = 65_536
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TASK_STATES = frozenset({"generating_strm", "pending_delivery"})
_ACTIVE_EXECUTIONS: dict[str, int] = {}
_EXECUTION_LOCK = threading.RLock()



class AssetDeliveryError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _stamp(value: datetime | None = None) -> str:
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _intent(row: sqlite3.Row | dict) -> DeliveryIntent:
    value = dict(row)
    return DeliveryIntent(
        id=value["id"], root_id=value["root_id"], relative_path=value["path"],
        frozen_cloud_root=value["cloud_root"],
        binding_version=int(value["binding_version"]),
        prepared_change_seq=int(value["prepared_change_seq"]),
        base_version_id=value["base_version_id"], expected_sha256=value["expected_sha256"],
        expected_size=int(value["expected_size"]), drive_id=value["drive_id"],
        cloud_path=value["cloud_path"], cloud_file_id=value["cloud_file_id"],
        pickcode_sha256=value["pickcode_sha256"], state=value["state"],
    )


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        raise RuntimeError("asset_delivery_requires_dedicated_connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def _parent(root_fd: int, ref: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    path = PurePosixPath(ref)
    parent = os.dup(root_fd)
    try:
        for part in path.parts[:-1]:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
                )
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o755, dir_fd=parent)
                    os.fsync(parent)
                except FileExistsError:
                    pass
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
                )
            os.close(parent)
            parent = child
        yield parent, path.name
    except OSError:
        raise CatalogReadError("delivery_parent_unavailable") from None
    finally:
        os.close(parent)


def _file_token(parent: int, name: str) -> tuple[int, ...] | None:
    try:
        value = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise CatalogReadError("file_unavailable") from None
    if stat.S_ISLNK(value.st_mode):
        raise CatalogReadError("symlink_not_followed")
    if not stat.S_ISREG(value.st_mode):
        raise CatalogReadError("not_regular_file")
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _atomic_publish(reader: RootReader, ref: str, payload: bytes, expected: tuple[int, ...] | None) -> None:
    """Replace only the exact predecessor checked by the caller."""
    with _parent(reader.fd, ref) as (parent, name):
        if _file_token(parent, name) != expected:
            raise AssetDeliveryError("delivery_file_version_conflict")
        temporary = f".{name}.{uuid4().hex}.tmp"
        fd = -1
        try:
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644, dir_fd=parent,
            )
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if _file_token(parent, name) != expected:
                raise AssetDeliveryError("delivery_file_version_conflict")
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.chmod(name, 0o644, dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


class AssetDelivery:
    """A dedicated-connection application service for durable asset delivery."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def execution(self, intent_id: str) -> Iterator[None]:
        """Hold the process-local claim across publish and atomic business commit."""
        owner = threading.get_ident()
        with _EXECUTION_LOCK:
            if intent_id in _ACTIVE_EXECUTIONS:
                raise AssetDeliveryError("delivery_execution_active")
            _ACTIVE_EXECUTIONS[intent_id] = owner
        try:
            yield
        finally:
            with _EXECUTION_LOCK:
                _ACTIVE_EXECUTIONS.pop(intent_id, None)

    @staticmethod
    def _assert_execution_owner(intent_id: str) -> None:
        with _EXECUTION_LOCK:
            owner = _ACTIVE_EXECUTIONS.get(intent_id)
            if owner is not None and owner != threading.get_ident():
                raise AssetDeliveryError("delivery_execution_active")

    def get_intent(self, intent_id: str) -> DeliveryIntent:
        row = self.conn.execute(
            "SELECT * FROM artifact_write_intent WHERE id = ?", (intent_id,),
        ).fetchone()
        if row is None:
            raise AssetDeliveryError("delivery_intent_missing")
        return _intent(row)

    @staticmethod
    def _organizer_proof(task: dict, transfer_job_id: str) -> OrganizerProof | None:
        raw = task.get("organizer_proof_json")
        if raw is None:
            return None
        try:
            value = json.loads(raw)
            if set(value) != {
                "schema", "transferJobId", "source", "target", "targetFolder",
                "rule", "decision",
            }:
                raise ValueError
            if set(value["source"]) != {"id", "path", "pickcode"}:
                raise ValueError
            if set(value["target"]) != {"id", "path", "pickcode"}:
                raise ValueError
            proof = OrganizerProof(
                schema=value["schema"], transfer_job_id=value["transferJobId"],
                source=OrganizerFileProof(**value["source"]),
                target=OrganizerFileProof(**value["target"]),
                target_folder=value["targetFolder"], rule=value["rule"],
                decision=value["decision"],
            )
            removed = proof.decision["removed"]
            if (
                type(proof.schema) is not int or proof.schema != 1
                or proof.transfer_job_id != transfer_job_id
                or proof.rule not in {"size", "quality"}
                or not isinstance(proof.decision, dict)
                or set(proof.decision) != {"rule", "axis", "kept", "removed"}
                or proof.decision["rule"] != proof.rule
                or not isinstance(removed, list)
                or proof.source.id == proof.target.id
                or proof.target_folder != str(PurePosixPath(proof.target.path).parent)
                or any(not isinstance(item, str) or not item for file in (
                    proof.source, proof.target,
                ) for item in (file.id, file.path, file.pickcode))
                or proof.decision["kept"].get("origin") != "library"
                or proof.decision["kept"].get("name") != PurePosixPath(proof.target.path).name
                or sum(
                    isinstance(item, dict)
                    and item.get("origin") == "incoming"
                    and item.get("name") == PurePosixPath(proof.source.path).name
                    for item in removed
                ) != 1
            ):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise AssetDeliveryError("delivery_organizer_proof_invalid") from None
        return proof

    def _validate_transfer_source(
        self, task: dict, transfer: dict, transfer_job_id: str,
    ) -> None:
        source_id = task.get("transferred_cloud_file_id")
        if not isinstance(source_id, str) or not source_id:
            raise AssetDeliveryError("delivery_transfer_file_unconfirmed")
        try:
            discovered = json.loads(transfer.get("discovered_files_json") or "null")
        except (TypeError, ValueError):
            discovered = None
        if (
            not isinstance(discovered, list)
            or not any(
                isinstance(item, dict) and item.get("id") == source_id
                for item in discovered
            )
        ):
            raise AssetDeliveryError("delivery_transfer_file_unconfirmed")
        proof = self._organizer_proof(task, transfer_job_id)
        if task["cloud_file_id"] == source_id:
            if proof is not None:
                raise AssetDeliveryError("delivery_organizer_proof_stale")
            return
        if (
            proof is None
            or (proof.source.id, proof.target.id, proof.target.path, proof.target.pickcode) != (
                source_id, task["cloud_file_id"], task["cloud_path"], task["pickcode"],
            )
        ):
            raise AssetDeliveryError("delivery_organizer_proof_invalid")

    @staticmethod
    def _validate_request(request: DeliveryRequest) -> None:
        path = PurePosixPath(request.relative_path)
        if (
            not request.relative_path or path.is_absolute() or ".." in path.parts
            or "\x00" in request.relative_path or "\\" in request.relative_path
            or str(path) != request.relative_path or path.suffix.lower() != ".strm"
        ):
            raise AssetDeliveryError("delivery_path_unsafe")
        if not _SHA256.fullmatch(request.expected_sha256):
            raise AssetDeliveryError("delivery_hash_invalid")
        if not 0 < request.expected_size <= MAX_STRM_BYTES:
            raise AssetDeliveryError("delivery_size_invalid")
        if request.binding_version < 1:
            raise AssetDeliveryError("delivery_binding_invalid")

    @staticmethod
    def _expected_relative_path(cloud_root: str, cloud_path: str) -> str:
        for value in (cloud_root, cloud_path):
            if (
                not value.startswith("/") or value.startswith("//")
                or "\x00" in value or "\\" in value
                or any(part in {"", ".", ".."} for part in value.split("/")[1:])
            ):
                raise AssetDeliveryError("delivery_cloud_path_unsafe")
        root = PurePosixPath(cloud_root)
        source = PurePosixPath(cloud_path)
        if (
            cloud_root == "/" or str(root) != cloud_root or str(source) != cloud_path
            or source == root or not source.is_relative_to(root)
        ):
            raise AssetDeliveryError("delivery_cloud_path_unsafe")
        return str(source.relative_to(root).with_suffix(".strm"))

    def _task_and_transfer(self, request: DeliveryRequest) -> tuple[dict, dict]:
        task_row = self.conn.execute(
            "SELECT * FROM pipeline_task WHERE id = ?", (request.task_id,),
        ).fetchone()
        if task_row is None:
            raise AssetDeliveryError("delivery_task_missing")
        task = dict(task_row)
        if task.get("completion_policy") != "asset_delivery_v1":
            raise AssetDeliveryError("delivery_policy_not_enabled")
        if task.get("delivery_hold_reason"):
            raise AssetDeliveryError("delivery_task_held")
        if task.get("organizer_intent_json") is not None:
            raise AssetDeliveryError("delivery_organizer_incomplete")
        if task["state"] not in _TASK_STATES:
            raise AssetDeliveryError("delivery_task_state_conflict")
        if task.get("strm_expected_sha256") not in {None, request.expected_sha256}:
            raise AssetDeliveryError("delivery_task_hash_conflict")
        required = ("cloud_drive_id", "cloud_file_id", "cloud_path", "pickcode")
        if any(not isinstance(task.get(field), str) or not task[field] for field in required):
            raise AssetDeliveryError("delivery_cloud_fact_missing")
        frozen_root = task.get("frozen_cloud_root")
        expected_path = task.get("expected_relative_path")
        if not isinstance(frozen_root, str) or not isinstance(expected_path, str):
            raise AssetDeliveryError("delivery_mapping_not_frozen")
        mapped_path = self._expected_relative_path(frozen_root, task["cloud_path"])
        if (
            request.frozen_cloud_root != frozen_root
            or request.relative_path != expected_path
            or mapped_path != expected_path
        ):
            raise AssetDeliveryError("delivery_cloud_mapping_conflict")
        transfer_row = self.conn.execute(
            "SELECT * FROM transfer_job WHERE id = ?", (request.transfer_job_id,),
        ).fetchone()
        linked = self.conn.execute(
            "SELECT 1 FROM transfer_job_task WHERE transfer_job_id = ? AND task_id = ?",
            (request.transfer_job_id, request.task_id),
        ).fetchone()
        if transfer_row is None or linked is None:
            raise AssetDeliveryError("delivery_transfer_fact_missing")
        transfer = dict(transfer_row)
        if (
            transfer["state"] != "completed"
            or transfer["drive_id"] != task["cloud_drive_id"]
            or transfer.get("receive_phase", "completed") != "completed"
        ):
            raise AssetDeliveryError("delivery_transfer_not_confirmed")
        self._validate_transfer_source(task, transfer, request.transfer_job_id)
        from app.services.episode_identity.execution_files import validated_output_task
        validated_output_task(self.conn,task)
        return task, transfer

    def prepare(self, request: DeliveryRequest, *, now: datetime | None = None) -> DeliveryIntent:
        """Persist or join one path reservation; no filesystem/provider I/O."""
        self._validate_request(request)
        stamp = _stamp(now)
        with _transaction(self.conn):
            root_row = self.conn.execute(
                "SELECT * FROM asset_root WHERE id = ?", (request.root_id,),
            ).fetchone()
            if root_row is None:
                raise AssetDeliveryError("delivery_root_missing")
            root = dict(root_row)
            if int(root["binding_version"]) != request.binding_version:
                raise AssetDeliveryError("delivery_binding_changed")
            if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_mutation_intent'").fetchone():
                if self.conn.execute(
                        "SELECT 1 FROM local_mutation_intent WHERE root_id=? AND path=? AND state='prepared'",
                        (request.root_id, request.relative_path)).fetchone():
                    raise AssetDeliveryError("delivery_path_busy")
            prior_claim = self.conn.execute(
                """SELECT i.*, c.transfer_job_id AS claim_transfer_job_id
                   FROM artifact_write_claim c
                   JOIN artifact_write_intent i ON i.id = c.intent_id
                   WHERE c.task_id = ?""", (request.task_id,),
            ).fetchone()
            if prior_claim is not None:
                prior = _intent(prior_claim)
                if (
                    prior.root_id != request.root_id
                    or prior.relative_path != request.relative_path
                    or prior.frozen_cloud_root != request.frozen_cloud_root
                    or prior.expected_sha256 != request.expected_sha256
                    or prior.expected_size != request.expected_size
                    or prior_claim["claim_transfer_job_id"] != request.transfer_job_id
                ):
                    raise AssetDeliveryError("delivery_task_intent_conflict")
                return prior

            task, _transfer = self._task_and_transfer(request)

            asset = self.conn.execute(
                "SELECT * FROM media_asset WHERE root_id = ? AND path = ?",
                (request.root_id, request.relative_path),
            ).fetchone()
            base_version = asset["current_version_id"] if asset else None
            active_row = self.conn.execute(
                """SELECT * FROM artifact_write_intent
                   WHERE root_id = ? AND path = ? AND state = 'prepared'""",
                (request.root_id, request.relative_path),
            ).fetchone()
            if active_row is not None:
                active = _intent(active_row)
                matching = (
                    active.binding_version == request.binding_version
                    and active.frozen_cloud_root == request.frozen_cloud_root
                    and active.base_version_id == base_version
                    and active.expected_sha256 == request.expected_sha256
                    and active.expected_size == request.expected_size
                    and active.drive_id == task["cloud_drive_id"]
                    and active.cloud_path == task["cloud_path"]
                    and active.cloud_file_id == task["cloud_file_id"]
                    and active.pickcode_sha256 == _digest(task["pickcode"])
                )
                if not matching:
                    raise AssetDeliveryError("delivery_path_busy")
                self.conn.execute(
                    "INSERT INTO artifact_write_claim VALUES (?, ?, ?, ?, ?)",
                    (active.id, request.task_id, request.transfer_job_id, task["state"], stamp),
                )
                self.conn.execute(
                    """UPDATE pipeline_task SET delivery_intent_id = ?,
                       asset_delivery_status = 'writing', business_stage = 'asset_delivery',
                       updated_at = ? WHERE id = ?""",
                    (active.id, stamp, request.task_id),
                )
                return active

            changed = self.conn.execute(
                """UPDATE asset_root SET change_seq = change_seq + 1,
                   health = 'incomplete', reason = 'delivery_prepared', updated_at = ?
                   WHERE id = ? AND binding_version = ?""",
                (stamp, request.root_id, request.binding_version),
            )
            if changed.rowcount != 1:
                raise AssetDeliveryError("delivery_binding_changed")
            prepared_seq = int(self.conn.execute(
                "SELECT change_seq FROM asset_root WHERE id = ?", (request.root_id,),
            ).fetchone()[0])
            intent_id = str(uuid4())
            self.conn.execute(
                """INSERT INTO artifact_write_intent
                   (id,root_id,path,cloud_root,binding_version,prepared_change_seq,base_version_id,
                    expected_sha256,expected_size,drive_id,cloud_path,cloud_file_id,
                    pickcode_sha256,state,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'prepared',?)""",
                (
                    intent_id, request.root_id, request.relative_path, request.frozen_cloud_root,
                    request.binding_version, prepared_seq, base_version,
                    request.expected_sha256, request.expected_size,
                    task["cloud_drive_id"], task["cloud_path"], task["cloud_file_id"],
                    _digest(task["pickcode"]), stamp,
                ),
            )
            self.conn.execute(
                "INSERT INTO artifact_write_claim VALUES (?, ?, ?, ?, ?)",
                (intent_id, request.task_id, request.transfer_job_id, task["state"], stamp),
            )
            self.conn.execute(
                """UPDATE pipeline_task SET delivery_intent_id = ?,
                   asset_delivery_status = 'writing', business_stage = 'asset_delivery',
                   updated_at = ? WHERE id = ?""",
                (intent_id, stamp, request.task_id),
            )
        return self.get_intent(intent_id)

    def _base_sha256(self, intent: DeliveryIntent) -> str | None:
        if intent.base_version_id is None:
            return None
        row = self.conn.execute(
            "SELECT observation_json FROM asset_version WHERE id = ?",
            (intent.base_version_id,),
        ).fetchone()
        if row is None:
            raise AssetDeliveryError("delivery_base_version_missing")
        try:
            value = json.loads(row[0])["sha256"]
        except (TypeError, ValueError, KeyError):
            raise AssetDeliveryError("delivery_base_version_invalid") from None
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise AssetDeliveryError("delivery_base_version_invalid")
        return value

    @staticmethod
    def _validate_payload(intent: DeliveryIntent, payload: bytes, key: bytes,
                          drive_ids: frozenset[str]) -> None:
        if len(payload) != intent.expected_size or hashlib.sha256(payload).hexdigest() != intent.expected_sha256:
            raise AssetDeliveryError("delivery_payload_mismatch")
        pointer = parse_video_pointer(payload, key, drive_ids)
        if (
            pointer.drive_id != intent.drive_id or pointer.cloud_path != intent.cloud_path
            or _digest(pointer.pickcode) != intent.pickcode_sha256
        ):
            raise AssetDeliveryError("delivery_pointer_mismatch")

    def _verified(self, intent: DeliveryIntent, read: bytes, size: int, mtime_ns: int,
                  key: bytes, drive_ids: frozenset[str], now: datetime | None) -> FileVerification:
        self._validate_payload(intent, read, key, drive_ids)
        pointer = parse_video_pointer(read, key, drive_ids)
        return FileVerification(
            intent_id=intent.id, sha256=intent.expected_sha256, size=size,
            mtime_ns=mtime_ns, drive_id=pointer.drive_id, cloud_path=pointer.cloud_path,
            pickcode_sha256=_digest(pointer.pickcode),
            verified_at=(now or datetime.now(timezone.utc)).astimezone(timezone.utc),
        )

    def publish_file(self, intent_id: str, content: str, *, signing_key: bytes,
                     drive_ids: frozenset[str], now: datetime | None = None) -> FileVerification:
        """Publish after predecessor CAS, then safely reread; never writes the DB."""
        if self.conn.in_transaction:
            raise RuntimeError("asset_delivery_file_io_in_transaction")
        self._assert_execution_owner(intent_id)
        intent = self.get_intent(intent_id)
        if intent.state not in {"prepared", "committed"}:
            raise AssetDeliveryError("delivery_intent_not_writable")
        payload = content.encode("utf-8")
        self._validate_payload(intent, payload, signing_key, drive_ids)
        root_row = self.conn.execute(
            "SELECT * FROM asset_root WHERE id = ?", (intent.root_id,),
        ).fetchone()
        if root_row is None or int(root_row["binding_version"]) != intent.binding_version:
            raise AssetDeliveryError("delivery_binding_changed")
        root = dict(root_row)
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
            with _parent(
                reader.fd, intent.relative_path, create=intent.base_version_id is None,
            ) as (parent, name):
                token = _file_token(parent, name)
            current = None
            if token is not None:
                current = reader.read(intent.relative_path, MAX_STRM_BYTES)
                current_hash = hashlib.sha256(current.data).hexdigest()
                if current_hash == intent.expected_sha256:
                    return self._verified(
                        intent, current.data, current.size, current.mtime_ns,
                        signing_key, drive_ids, now,
                    )
                if intent.state == "committed":
                    raise AssetDeliveryError("delivery_file_version_conflict")
                if current_hash != self._base_sha256(intent):
                    raise AssetDeliveryError("delivery_file_version_conflict")
            elif intent.base_version_id is not None or intent.state == "committed":
                raise AssetDeliveryError("delivery_file_version_conflict")
            _atomic_publish(reader, intent.relative_path, payload, token)
            read = reader.read(intent.relative_path, MAX_STRM_BYTES)
            verify_binding(reader, root)
            return self._verified(
                intent, read.data, read.size, read.mtime_ns, signing_key, drive_ids, now,
            )

    def recover_file(self, intent_id: str, *, signing_key: bytes,
                     drive_ids: frozenset[str], now: datetime | None = None) -> FileVerification:
        """Read an already-published file; never reconstruct or overwrite it."""
        if self.conn.in_transaction:
            raise RuntimeError("asset_delivery_file_io_in_transaction")
        self._assert_execution_owner(intent_id)
        intent = self.get_intent(intent_id)
        root_row = self.conn.execute(
            "SELECT * FROM asset_root WHERE id = ?", (intent.root_id,),
        ).fetchone()
        if root_row is None or int(root_row["binding_version"]) != intent.binding_version:
            raise AssetDeliveryError("delivery_binding_changed")
        root = dict(root_row)
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
            read = reader.read(intent.relative_path, MAX_STRM_BYTES)
            verify_binding(reader, root)
        return self._verified(
            intent, read.data, read.size, read.mtime_ns, signing_key, drive_ids, now,
        )

    def _identity(self,tasks: list[dict]) -> dict:
        from app.services.episode_identity.execution_files import validated_output_task
        identities = []
        boundaries = []
        for task in tasks:
            task=validated_output_task(self.conn,task)
            if task["media_kind"] == "movie":
                value = {"kind": "movie", "tmdb_id": int(task["tmdb_id"]),
                         "season": None, "episode": None}
            else:
                value = {"kind": "tv", "tmdb_id": int(task["tmdb_id"]),
                         "season": int(task["season"]), "episode": int(task["episode"])}
            identities.append(value)
            context=json.loads(task.get('delivery_context_json') or '{}')
            boundaries.append({key:context.get(key) for key in (
                'schema','episode_identity_id','root_id','binding_version','drive_id','naming_json',
                'cloud_root','settings_sha256','quality_policy_sha256',
            )})
        if any(value != identities[0] for value in identities[1:]):
            raise AssetDeliveryError("delivery_identity_conflict")
        if any(b['schema']==2 for b in boundaries) and any(boundary!=boundaries[0] for boundary in boundaries[1:]):
            raise AssetDeliveryError('delivery_output_scope_conflict')
        return identities[0]

    def _advance_task(self, task: dict, target: str, stage: str,
                      detail: str, stamp: str) -> None:
        """Mirror one existing legal transition inside the delivery transaction."""
        source = task["state"]
        changed = self.conn.execute(
            """UPDATE pipeline_task SET state=?,updated_at=?
               WHERE id=? AND state=? AND completion_policy='asset_delivery_v1'""",
            (target, stamp, task["id"], source),
        )
        if changed.rowcount != 1:
            raise AssetDeliveryError("delivery_task_state_conflict")
        self.conn.execute(
            """INSERT INTO pipeline_event
               (id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
               VALUES (?,?,?,?,?,?,'info',?,?)""",
            (str(uuid4()), task["id"], task.get("subscription_id"), stage,
             source, target, detail, stamp),
        )
        task["state"] = target

    def commit(self, verification: FileVerification, *, now: datetime | None = None) -> dict:
        """Atomically commit asset, receipts, tasks and independent follow-up intents."""
        stamp = _stamp(now)
        preview = self.get_intent(verification.intent_id)
        if preview.state == "prepared":
            root_row = self.conn.execute(
                "SELECT * FROM asset_root WHERE id = ?", (preview.root_id,),
            ).fetchone()
            if root_row is None or int(root_row["binding_version"]) != preview.binding_version:
                raise AssetDeliveryError("delivery_binding_changed")
            root = dict(root_row)
            try:
                with RootReader(Path(root["path"])) as reader:
                    verify_binding(reader, root)
                    current = reader.read(preview.relative_path, MAX_STRM_BYTES)
                    verify_binding(reader, root)
            except CatalogReadError:
                raise AssetDeliveryError("delivery_file_changed_after_verification") from None
            if (
                current.size != verification.size
                or current.mtime_ns != verification.mtime_ns
                or hashlib.sha256(current.data).hexdigest() != verification.sha256
            ):
                raise AssetDeliveryError("delivery_file_changed_after_verification")
        with _transaction(self.conn):
            intent_row = self.conn.execute(
                "SELECT * FROM artifact_write_intent WHERE id = ?", (verification.intent_id,),
            ).fetchone()
            if intent_row is None:
                raise AssetDeliveryError("delivery_intent_missing")
            intent = _intent(intent_row)
            if intent.state == "committed":
                rows = self.conn.execute(
                    "SELECT * FROM asset_delivery_receipt WHERE intent_id = ? ORDER BY task_id",
                    (intent.id,),
                ).fetchall()
                return {"intent": asdict(intent), "receipts": [dict(row) for row in rows],
                        "idempotent": True}
            if intent.state != "prepared":
                raise AssetDeliveryError("delivery_intent_not_committable")
            if (
                verification.sha256 != intent.expected_sha256
                or verification.size != intent.expected_size
                or verification.drive_id != intent.drive_id
                or verification.cloud_path != intent.cloud_path
                or verification.pickcode_sha256 != intent.pickcode_sha256
            ):
                raise AssetDeliveryError("delivery_verification_mismatch")
            root_row = self.conn.execute(
                "SELECT * FROM asset_root WHERE id = ?", (intent.root_id,),
            ).fetchone()
            if root_row is None or int(root_row["binding_version"]) != intent.binding_version:
                raise AssetDeliveryError("delivery_binding_changed")
            asset_row = self.conn.execute(
                "SELECT * FROM media_asset WHERE root_id = ? AND path = ?",
                (intent.root_id, intent.relative_path),
            ).fetchone()
            current_version = asset_row["current_version_id"] if asset_row else None
            if current_version != intent.base_version_id:
                raise AssetDeliveryError("delivery_asset_version_conflict")

            claims = self.conn.execute(
                "SELECT * FROM artifact_write_claim WHERE intent_id = ? ORDER BY task_id",
                (intent.id,),
            ).fetchall()
            if not claims:
                raise AssetDeliveryError("delivery_claim_missing")
            tasks: list[dict] = []
            for claim in claims:
                task_row = self.conn.execute(
                    "SELECT * FROM pipeline_task WHERE id = ?", (claim["task_id"],),
                ).fetchone()
                if task_row is None:
                    raise AssetDeliveryError("delivery_task_missing")
                task = dict(task_row)
                if task.get("delivery_hold_reason"):
                    raise AssetDeliveryError("delivery_task_held")
                if task.get("organizer_intent_json") is not None:
                    raise AssetDeliveryError("delivery_organizer_incomplete")
                if (
                    task["completion_policy"] != "asset_delivery_v1"
                    or task["state"] != claim["frozen_task_state"]
                ):
                    raise AssetDeliveryError("delivery_task_state_conflict")
                transfer_row = self.conn.execute(
                    "SELECT * FROM transfer_job WHERE id = ?", (claim["transfer_job_id"],),
                ).fetchone()
                if transfer_row is None:
                    raise AssetDeliveryError("delivery_transfer_fact_missing")
                self._validate_transfer_source(
                    task, dict(transfer_row), claim["transfer_job_id"],
                )
                try:
                    required = (
                        "frozen_cloud_root", "expected_relative_path", "cloud_path",
                        "cloud_drive_id", "cloud_file_id", "pickcode",
                    )
                    if any(not isinstance(task.get(field), str) for field in required):
                        raise AssetDeliveryError("delivery_task_state_conflict")
                    mapped_path = self._expected_relative_path(
                        task["frozen_cloud_root"], task["cloud_path"],
                    )
                except (AssetDeliveryError, KeyError, TypeError, AttributeError):
                    raise AssetDeliveryError("delivery_task_state_conflict") from None
                if (
                    task["frozen_cloud_root"] != intent.frozen_cloud_root
                    or task["expected_relative_path"] != intent.relative_path
                    or mapped_path != intent.relative_path
                    or task["cloud_drive_id"] != intent.drive_id
                    or task["cloud_file_id"] != intent.cloud_file_id
                    or _digest(task["pickcode"]) != intent.pickcode_sha256
                ):
                    raise AssetDeliveryError("delivery_task_state_conflict")
                tasks.append(task)
            identity = self._identity(tasks)

            changed = self.conn.execute(
                """UPDATE asset_root SET change_seq = change_seq + 1,
                   health = 'incomplete', reason = 'local_change_pending', updated_at = ?
                   WHERE id = ? AND binding_version = ?""",
                (stamp, intent.root_id, intent.binding_version),
            )
            if changed.rowcount != 1:
                raise AssetDeliveryError("delivery_binding_changed")
            committed_seq = int(self.conn.execute(
                "SELECT change_seq FROM asset_root WHERE id = ?", (intent.root_id,),
            ).fetchone()[0])
            scan_id = "delivery:" + intent.id
            self.conn.execute(
                """INSERT OR IGNORE INTO asset_scan
                   (id,root_id,binding_version,base_change_seq,status,started_at,
                    lease_until,finished_at,reason,strm_count,nfo_count)
                   VALUES (?,?,?,?, 'delivery',?,?,?,?,1,0)""",
                (
                    scan_id, intent.root_id, intent.binding_version, committed_seq,
                    verification.verified_at.isoformat(), stamp, stamp, "asset_delivery_v1",
                ),
            )
            asset_id = asset_row["id"] if asset_row else str(
                uuid5(NAMESPACE_URL, f"mediaauto:asset:{intent.root_id}:{intent.relative_path}")
            )
            if asset_row is None:
                self.conn.execute(
                    """INSERT INTO media_asset
                       (id,root_id,path,state,first_seen_scan_id,last_seen_scan_id)
                       VALUES (?,?,?,'present',?,?)""",
                    (asset_id, intent.root_id, intent.relative_path, scan_id, scan_id),
                )
            observation = {
                "path": intent.relative_path, "sha256": verification.sha256,
                "size": verification.size, "mtime_ns": verification.mtime_ns,
                "status": "verified", "ownership": "managed",
                "identity": identity, "identity_source": "delivery_receipt",
            }
            fingerprint_fields = {
                key: value for key, value in observation.items() if key not in {"mtime_ns", "size"}
            }
            fingerprint = hashlib.sha256(
                json.dumps(fingerprint_fields, sort_keys=True).encode(),
            ).hexdigest()
            version_id = str(uuid5(NAMESPACE_URL, f"mediaauto:version:{asset_id}:{fingerprint}"))
            self.conn.execute(
                """INSERT OR IGNORE INTO asset_version
                   (id,asset_id,fingerprint,observation_json,scan_id,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (version_id, asset_id, fingerprint, json.dumps(observation, sort_keys=True),
                 scan_id, stamp),
            )
            current = self.conn.execute(
                "SELECT current_version_id FROM media_asset WHERE id = ?", (asset_id,),
            ).fetchone()[0]
            if current != intent.base_version_id:
                raise AssetDeliveryError("delivery_asset_version_conflict")
            self.conn.execute(
                """UPDATE media_asset SET current_version_id=?,state='present',
                   last_seen_scan_id=?,missing_since=NULL,missing_count=0 WHERE id=?""",
                (version_id, scan_id, asset_id),
            )

            receipt_rows = []
            for claim, task in zip(claims, tasks, strict=True):
                receipt_id = str(uuid5(NAMESPACE_URL, f"mediaauto:receipt:{intent.id}:{task['id']}"))
                self.conn.execute(
                    """INSERT INTO asset_delivery_receipt
                       (id,intent_id,task_id,transfer_job_id,asset_id,asset_version_id,
                        root_id,path,expected_sha256,drive_id,cloud_path,cloud_file_id,
                        cloud_root,binding_version,change_seq,completion_policy,verified_at,committed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'asset_delivery_v1',?,?)""",
                    (
                        receipt_id, intent.id, task["id"], claim["transfer_job_id"],
                        asset_id, version_id, intent.root_id, intent.relative_path,
                        intent.expected_sha256, intent.drive_id, intent.cloud_path,
                        intent.cloud_file_id, intent.frozen_cloud_root,
                        intent.binding_version, committed_seq,
                        verification.verified_at.isoformat(), stamp,
                    ),
                )
                if task["state"] == "generating_strm":
                    self._advance_task(
                        task, "pending_delivery", "strm", "STRM 已安全写入 NAS", stamp,
                    )
                self._advance_task(
                    task, "awaiting_delivery", "asset_delivery", "STRM 已验证，等待提交资产交付", stamp,
                )
                updated = self.conn.execute(
                    """UPDATE pipeline_task SET state='completed', completed_at=COALESCE(completed_at,?),
                       updated_at=?,strm_expected_sha256=?,local_strm_path=?,
                       delivery_receipt_id=?,asset_delivery_status='delivered',
                       business_stage='asset_delivered',lease_until=NULL,next_run_at=NULL,
                       failure_stage=NULL,failure_code=NULL,failure_detail=NULL,retryable=0
                       WHERE id=? AND state=? AND completion_policy='asset_delivery_v1'""",
                    (
                        stamp, stamp, intent.expected_sha256,
                        str(Path(root_row["path"]) / intent.relative_path),
                        receipt_id, task["id"], "awaiting_delivery",
                    ),
                )
                if updated.rowcount != 1:
                    raise AssetDeliveryError("delivery_task_state_conflict")
                self.conn.execute(
                    """INSERT INTO pipeline_event
                       (id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
                       VALUES (?,?,?,'asset_delivery','awaiting_delivery','completed','info',?,?)""",
                    (str(uuid4()), task["id"], task.get("subscription_id"),
                     "资产已交付", stamp),
                )
                receipt_rows.append(receipt_id)

            from app.services.episode_identity.asset_binding import bind_delivered_version
            bind_delivered_version(self.conn,version_id,tasks,receipt_rows)
            source_receipt = receipt_rows[0]
            size_intent_id = str(uuid5(NAMESPACE_URL, f"mediaauto:size:{version_id}"))
            self.conn.execute(
                """INSERT OR IGNORE INTO video_size_collection_intent
                   (id,root_id,asset_version_id,source_receipt_id,path,strm_sha256,
                    state,created_at,updated_at) VALUES (?,?,?,?,?,?,'pending',?,?)""",
                (size_intent_id, intent.root_id, version_id, source_receipt,
                 intent.relative_path, intent.expected_sha256, stamp, stamp),
            )
            observation_id = str(uuid5(NAMESPACE_URL, f"mediaauto:presentation:{version_id}"))
            self.conn.execute(
                """INSERT OR IGNORE INTO presentation_observation
                   (id,root_id,asset_version_id,source_receipt_id,state,created_at,updated_at)
                   VALUES (?,?,?,?,'pending',?,?)""",
                (observation_id, intent.root_id, version_id, source_receipt, stamp, stamp),
            )
            self.conn.execute(
                """UPDATE artifact_write_intent SET state='committed',committed_change_seq=?,
                   committed_at=?,error_code=NULL WHERE id=? AND state='prepared'""",
                (committed_seq, stamp, intent.id),
            )
        committed = self.get_intent(intent.id)
        receipts = self.conn.execute(
            "SELECT * FROM asset_delivery_receipt WHERE intent_id=? ORDER BY task_id",
            (intent.id,),
        ).fetchall()
        return {"intent": asdict(committed), "receipts": [dict(row) for row in receipts],
                "idempotent": False}

    def pending_size_intents(self, *, limit: int = 100) -> list[dict]:
        """Expose delivery-created work to the size maintenance job handler."""
        return [dict(row) for row in self.conn.execute(
            """SELECT * FROM video_size_collection_intent WHERE state = 'pending'
               ORDER BY created_at, id LIMIT ?""", (max(1, min(int(limit), 1000)),),
        )]

    def recoverable_intents(self, *, root_id: str | None = None,
                            limit: int = 100) -> list[dict]:
        """List durable filesystem/DB gaps for a restart worker to reconcile."""
        params: list[object] = []
        scope = ""
        if root_id is not None:
            scope = " AND root_id = ?"
            params.append(root_id)
        params.append(max(1, min(int(limit), 1000)))
        with _EXECUTION_LOCK:
            active = set(_ACTIVE_EXECUTIONS)
        rows = self.conn.execute(
            f"""SELECT * FROM artifact_write_intent WHERE state = 'prepared'{scope}
                AND NOT EXISTS (SELECT 1 FROM artifact_write_claim c
                    JOIN pipeline_task t ON t.id=c.task_id
                    WHERE c.intent_id=artifact_write_intent.id
                      AND t.lease_until > ? AND t.state IN ('generating_strm','pending_delivery'))
                ORDER BY created_at, id LIMIT ?""", (*params[:-1], _stamp(), params[-1]),
        )
        return [dict(row) for row in rows if row['id'] not in active]

    def bind_size_job(self, intent_id: str, job_id: str, *, now: datetime | None = None) -> dict:
        """Bind one size maintenance job; this service never runs a provider client."""
        stamp = _stamp(now)
        with _transaction(self.conn):
            row = self.conn.execute(
                "SELECT * FROM video_size_collection_intent WHERE id = ?", (intent_id,),
            ).fetchone()
            if row is None:
                raise AssetDeliveryError("delivery_size_intent_missing")
            if row["state"] == "running" and row["job_id"] == job_id:
                return dict(row)
            if row["state"] != "pending" or row["job_id"] is not None:
                raise AssetDeliveryError("delivery_size_intent_claimed")
            self.conn.execute(
                """UPDATE video_size_collection_intent
                   SET state='running',job_id=?,updated_at=? WHERE id=? AND state='pending'""",
                (job_id, stamp, intent_id),
            )
        return dict(self.conn.execute(
            "SELECT * FROM video_size_collection_intent WHERE id = ?", (intent_id,),
        ).fetchone())

    def finish_size_job(self, intent_id: str, job_id: str, *, succeeded: bool,
                        now: datetime | None = None) -> dict:
        stamp = _stamp(now)
        target = "completed" if succeeded else "failed"
        with _transaction(self.conn):
            changed = self.conn.execute(
                """UPDATE video_size_collection_intent SET state=?,updated_at=?
                   WHERE id=? AND state='running' AND job_id=?""",
                (target, stamp, intent_id, job_id),
            )
            if changed.rowcount != 1:
                row = self.conn.execute(
                    "SELECT state,job_id FROM video_size_collection_intent WHERE id=?",
                    (intent_id,),
                ).fetchone()
                if row is None:
                    raise AssetDeliveryError("delivery_size_intent_missing")
                if row["state"] != target or row["job_id"] != job_id:
                    raise AssetDeliveryError("delivery_size_intent_job_conflict")
        return dict(self.conn.execute(
            "SELECT * FROM video_size_collection_intent WHERE id = ?", (intent_id,),
        ).fetchone())

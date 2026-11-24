"""Recoverable size maintenance. Scheduler enqueues; workers own all file/network I/O."""

import asyncio
import json
import re
import stat
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from app.application.asset_inventory import catalog_transaction
from app.config import AppPaths
from app.db import CloudDriveRepo
from app.pipeline_store import iso, utcnow
from app.repositories import require_drive_for_binding
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore
from app.services.pan115 import make_drive_client
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115RiskError, Pan115TransientError
from app.services.strm_video_sizes import collect_video_sizes
from app.services.video_size_evidence import validate_video_size_report
from app.services.video_size_head_exception import (
    MAX_ALLOWLIST_BYTES,
    VideoSizeHeadExceptionError,
    merge_head_supplement,
    supplement_missing_sizes,
)
from app.services.video_size_maintenance import (
    VideoSizeMaintenanceError, merge_video_size_report, plan_video_size_maintenance,
    validate_current_video_sizes,
)
from app.services.video_size_publication import (
    MAX_BUNDLE_BYTES, SizeGeneration, SizePublicationError, SizePublicationStore,
    decode, digest, entry_validity, load_size_publication,
)
from app.services.video_size_state import VideoSizeState

from .asset_jobs import catalog_connection
from .capabilities import JobExecution

from .constants import ACTIVE_STATES, _CancelledAtCheckpoint, _JobDeferred, _json
from .video_size_jobs import credential_digest, report_path, save_report


def evidence_path() -> Path:
    return AppPaths.ROOT / 'video-size-evidence' / 'active.json'


def head_exception_path() -> Path:
    return evidence_path().parent / 'head-exceptions.json'


def head_exception_digest() -> str | None:
    """Return the exact private allowlist revision, or None when disabled."""
    path = head_exception_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise VideoSizeMaintenanceError('size_head_allowlist_unavailable') from None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise VideoSizeMaintenanceError('size_head_allowlist_not_private')
    try:
        with RootReader(path.parent) as reader:
            raw = reader.read(path.name, MAX_ALLOWLIST_BYTES).data
            if not reader.unchanged():
                raise CatalogReadError('allowlist_changed')
        return digest(raw)
    except (CatalogReadError, OSError):
        raise VideoSizeMaintenanceError('size_head_allowlist_unavailable') from None


def _immutable_report(report_id: str) -> tuple[dict, str]:
    path = report_path(report_id)
    try:
        with RootReader(path.parent) as reader:
            raw = reader.read(path.name, 64 * 1024 * 1024).data
            if not reader.unchanged():
                raise CatalogReadError('report_changed')
        return decode(raw), digest(raw)
    except (CatalogReadError, OSError, SizePublicationError):
        raise VideoSizeMaintenanceError('size_collection_report_invalid') from None


def _head_supplement_record(
    job: dict, frozen: dict, source_sha256: str, supplement: dict,
) -> dict:
    return {
        'schema': 1,
        'kind': 'video-size-head-supplement',
        'supplement_id': frozen['headSupplementId'],
        'parent_job_id': job['id'],
        'source_report_sha256': source_sha256,
        'allowlist_sha256': frozen['headExceptionsSha256'],
        'root_id': job['target_id'],
        'binding_version': frozen['bindingVersion'],
        'account_context': frozen['credentials'],
        'agent_binding_digest': frozen['agentBinding'],
        'created_at': utcnow().isoformat(),
        **supplement,
    }


def _validate_head_supplement_record(
    value: dict, job: dict, frozen: dict, source_sha256: str,
) -> dict:
    fields = {
        'schema', 'kind', 'supplement_id', 'parent_job_id', 'source_report_sha256',
        'allowlist_sha256', 'root_id', 'binding_version', 'account_context',
        'agent_binding_digest', 'created_at', 'entries', 'entry_times', 'audits',
    }
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or type(value.get('schema')) is not int
        or value.get('schema') != 1
        or value.get('kind') != 'video-size-head-supplement'
        or value.get('supplement_id') != frozen.get('headSupplementId')
        or value.get('parent_job_id') != job['id']
        or value.get('source_report_sha256') != source_sha256
        or value.get('allowlist_sha256') != frozen.get('headExceptionsSha256')
        or value.get('root_id') != job['target_id']
        or value.get('binding_version') != frozen['bindingVersion']
        or value.get('account_context') != frozen['credentials']
        or value.get('agent_binding_digest') != frozen['agentBinding']
        or not isinstance(value.get('created_at'), str)
    ):
        raise VideoSizeMaintenanceError('size_head_supplement_invalid')
    return {key: value[key] for key in ('entries', 'entry_times', 'audits')}


def _head_provenance(
    frozen: dict, source_sha256: str, supplement_sha256: str, supplement: dict,
) -> dict:
    return {
        'kind': 'video-size-head-supplement',
        'report_id': frozen['headSupplementId'],
        'source_report_sha256': source_sha256,
        'supplement_sha256': supplement_sha256,
        'allowlist_sha256': frozen['headExceptionsSha256'],
        'audits': supplement['audits'],
    }


def _validate_head_provenance_files(report: dict, job: dict, frozen: dict) -> None:
    provenance = report.get('head_supplement')
    if provenance is None:
        return
    fields = {
        'kind', 'report_id', 'source_report_sha256', 'supplement_sha256',
        'allowlist_sha256', 'audits',
    }
    if (
        not isinstance(provenance, dict)
        or set(provenance) != fields
        or provenance.get('kind') != 'video-size-head-supplement'
        or provenance.get('report_id') != frozen.get('headSupplementId')
        or provenance.get('allowlist_sha256') != frozen.get('headExceptionsSha256')
    ):
        raise VideoSizeMaintenanceError('size_head_supplement_invalid')
    _source, source_sha256 = _immutable_report(job['id'])
    stored, supplement_sha256 = _immutable_report(provenance['report_id'])
    supplement = _validate_head_supplement_record(
        stored, job, frozen, source_sha256,
    )
    if provenance != _head_provenance(
        frozen, source_sha256, supplement_sha256, supplement,
    ):
        raise VideoSizeMaintenanceError('size_head_supplement_invalid')


def agent_binding() -> tuple[dict, str]:
    path = evidence_path().parent / 'agent-binding.json'
    try:
        with RootReader(path.parent) as reader:
            raw = reader.read(path.name, 4096).data
        value = decode(raw)
        fields = {'agent_id', 'drive_account_id', 'agent_token_sha256'}
        if (set(value) != fields
            or any(not isinstance(value[k], str) or not 1 <= len(value[k]) <= 256 for k in fields)
            or re.fullmatch(r'[0-9a-f]{64}', value['agent_token_sha256']) is None):
            raise ValueError
        return value, digest(raw)
    except (ValueError, OSError):
        raise VideoSizeMaintenanceError('size_agent_binding_missing') from None


def active_report() -> tuple[dict | None, str | None]:
    path = evidence_path()
    marker = AppPaths.ROOT / 'video-size-lifecycle-required.json'
    required = False
    try:
        marker.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        raise VideoSizeMaintenanceError('size_lifecycle_marker_invalid') from None
    else:
        try:
            with RootReader(marker.parent) as reader:
                value = decode(reader.read(marker.name, 4096).data)
                if (value != {'schema': 1, 'required': True}
                    or type(value.get('schema')) is not int or not reader.unchanged()):
                    raise ValueError
            required = True
        except (ValueError, OSError):
            raise VideoSizeMaintenanceError('size_lifecycle_marker_invalid') from None
    if not path.exists() and not path.is_symlink():
        if required:
            raise VideoSizeMaintenanceError('size_active_publication_missing')
        return None, None
    try:
        loaded = load_size_publication(path, 'evidence')
    except SizePublicationError as exc:
        reason = 'size_active_generation_required' if str(exc) == 'size_publication_generation_required' else 'size_active_publication_invalid'
        raise VideoSizeMaintenanceError(reason) from None
    if required and loaded.revision.generation is None:
        raise VideoSizeMaintenanceError('size_active_generation_required')
    validate_video_size_report(loaded.manifest)
    return loaded.manifest, loaded.revision.pointer_sha256


def candidate_report(revision: SizeGeneration) -> dict:
    with RootReader(evidence_path().parent) as reader:
        raw = reader.read(f'generations/{revision.generation}.json', MAX_BUNDLE_BYTES).data
    if digest(raw) != revision.bundle_sha256:
        raise SizePublicationError('size_publication_digest_mismatch')
    value = decode(raw)['evidence']
    validate_video_size_report(value)
    return value


def confirmed_relay(revision: SizeGeneration, count: int, switched_at: str) -> str | None:
    try:
        path = AppPaths.ROOT / 'video-size-relay-status'
        with RootReader(path) as reader:
            value = decode(reader.read('loaded.json', 8192).data)
            if not reader.unchanged():
                return None
        checked = datetime.fromisoformat(value['validated_at'])
        now = utcnow()
        if (checked.tzinfo is None or not -5 <= (now - checked).total_seconds() <= 120
            or checked < datetime.fromisoformat(switched_at) - timedelta(seconds=5)
            or value.get('ready') is not True or value.get('generation') != revision.generation
            or value.get('bundle_sha256') != revision.bundle_sha256
            or value.get('pointer_sha256') != revision.pointer_sha256
            or type(value.get('scope_count')) is not int or value['scope_count'] != count):
            return None
        return checked.isoformat()
    except (ValueError, OSError, KeyError, TypeError):
        return None


def publication_binding(revision: SizeGeneration | None = None) -> dict:
    if revision is None:
        loaded = load_size_publication(evidence_path(), 'relay')
        if loaded.revision.generation is None:
            raise VideoSizeMaintenanceError('size_relay_migration_required')
        relay = loaded.manifest
    else:
        with RootReader(evidence_path().parent) as reader:
            raw = reader.read(f'generations/{revision.generation}.json', MAX_BUNDLE_BYTES).data
        if digest(raw) != revision.bundle_sha256:
            raise SizePublicationError('size_publication_digest_mismatch')
        relay = decode(raw)['relay']
    return {k: relay[k] for k in ('agent_id', 'drive_account_id', 'agent_token_sha256')}


def require_dynamic_relay(expected_pointer: str | None = None) -> None:
    """Prove the running relay can load the current base before any CAS switch."""
    try:
        loaded = load_size_publication(evidence_path(), 'relay')
        revision = loaded.revision
        if revision.generation is None or (expected_pointer is not None and revision.pointer_sha256 != expected_pointer):
            raise ValueError
        path = AppPaths.ROOT / 'video-size-relay-status'
        with RootReader(path) as reader:
            value = decode(reader.read('capability.json', 8192).data)
            if not reader.unchanged():
                raise ValueError
        checked = datetime.fromisoformat(value['validated_at'])
        if (checked.tzinfo is None or not -5 <= (utcnow() - checked).total_seconds() <= 120
            or value.get('mode') != 'directory' or value.get('identity_verified') is not True
            or value.get('generation') != revision.generation
            or value.get('bundle_sha256') != revision.bundle_sha256
            or value.get('pointer_sha256') != revision.pointer_sha256
            or value.get('scope_count') != len(loaded.manifest['entries'])):
            raise ValueError
        if publication_binding() != agent_binding()[0]:
            raise VideoSizeMaintenanceError('size_agent_rebind_requires_review')
    except VideoSizeMaintenanceError:
        raise
    except (ValueError, OSError, KeyError, TypeError):
        raise VideoSizeMaintenanceError('size_relay_migration_required') from None


def error_code(exc: Exception) -> str:
    if isinstance(exc, (
        VideoSizeMaintenanceError, VideoSizeHeadExceptionError,
        SizePublicationError, CatalogStateError,
    )):
        value = str(exc)
        if re.fullmatch('[a-z0-9_]{1,100}', value):
            return value
    return 'size_maintenance_unavailable'


class VideoSizeMaintenanceJobs:
    def __init__(self, execution: JobExecution, context: Callable[..., tuple[dict, dict]], *,
                 reconcile_confirmed: Callable[..., dict] | None = None):
        self.execution = execution
        self.state = VideoSizeState(execution.conn)
        self.size_context = context
        self.reconcile_confirmed = reconcile_confirmed

    async def _io(self, operation, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Never leave a detached thread switching a pointer after shutdown.
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            raise

    def enqueue(self, root_id: str, *, renew_all: bool = False, source: str = 'manual') -> dict:
        root, drives = self.size_context(root_id, require_healthy=True)
        _, binding_digest = agent_binding()
        head_digest = head_exception_digest()
        policy = self.state.policy(root_id)
        if source != 'manual' and not policy['enabled']:
            raise VideoSizeMaintenanceError('size_maintenance_disabled')
        if source == 'manual' or policy['auto_publish']:
            require_dynamic_relay()
        pending = self.state.pending(root_id)
        if pending:
            owner = self.execution.conn.execute('SELECT * FROM job_run WHERE id=?', (pending['job_id'],)).fetchone()
            if owner and owner['state'] in ACTIVE_STATES:
                intent = _json(owner['metadata_json'])
                if not renew_all or intent.get('renewAll'):
                    return self.execution.public({'job': dict(owner), 'deduplicated': True})
        return self.execution.public(self.execution.jobs.enqueue(
            module='system', kind='strm_video_size_maintain', title='维护原视频大小',
            source=source, target_type='asset_root', target_id=root_id,
            mode=('manual_renew_all' if renew_all else 'manual_maintain') if source == 'manual' else 'maintain',
            priority=45 if source == 'manual' else 75,
            metadata={'bindingVersion': root['binding_version'], 'renewAll': renew_all,
                      'publish': source == 'manual' or bool(policy['auto_publish']),
                      'automatic': source != 'manual', 'agentBinding': binding_digest,
                      'credentials': {k: credential_digest(v) for k, v in drives.items()},
                      'signingKey': digest(load_signing_key(AppPaths.STRM_KEY)),
                      'headExceptionsSha256': head_digest,
                      'headSupplementId': str(uuid.uuid4()) if head_digest else None},
            progress_total=4, progress_unit='阶段',
        ))

    def enqueue_due(self, now: datetime | None = None) -> int:
        """Database only: no media, manifest, credentials, or provider reads here."""
        now = now or utcnow()
        count = 0
        for root_id in self.state.due(now):
            # Context is deliberately frozen by the worker, not the scheduler.
            self.execution.jobs.enqueue(
                module='system', kind='strm_video_size_maintain', title='维护原视频大小',
                source='scheduled', target_type='asset_root', target_id=root_id,
                mode='maintain', priority=75, metadata={'automatic': True},
                progress_total=4, progress_unit='阶段',
            )
            with catalog_transaction(self.execution.conn):
                self.state.scheduled(root_id, now)
            count += 1
        return count

    def retry(self, job_id: str) -> dict:
        job = self.execution.jobs.get(job_id)
        if job['kind'] != 'strm_video_size_maintain' or job['state'] != 'failed':
            raise ValueError('仅失败的大小维护任务可以重新核验')
        # A failed/switched publication is immutable audit evidence. Start a
        # fresh operation against current facts instead of replaying its journal.
        return self.enqueue(job['target_id'], renew_all=bool(_json(job['metadata_json']).get('renewAll')))

    def configure(self, root_id: str, enabled: bool, auto_publish: bool) -> None:
        self.size_context(root_id, require_healthy=enabled)
        if enabled:
            agent_binding()
            if auto_publish:
                require_dynamic_relay()
        with catalog_transaction(self.execution.conn):
            self.state.configure(root_id, enabled, auto_publish)

    def _freeze(self, job: dict) -> dict:
        frozen = _json(job['metadata_json'])
        changed = False
        if 'bindingVersion' not in frozen:
            root, drives = self.size_context(job['target_id'], require_healthy=True)
            policy = self.state.policy(root['id'])
            if not policy['enabled']:
                raise VideoSizeMaintenanceError('size_maintenance_disabled')
            _, binding_digest = agent_binding()
            frozen.update(bindingVersion=root['binding_version'], renewAll=False,
                          publish=bool(policy['auto_publish']), agentBinding=binding_digest,
                          credentials={k: credential_digest(v) for k, v in drives.items()},
                          signingKey=digest(load_signing_key(AppPaths.STRM_KEY)))
            changed = True
        if 'headExceptionsSha256' not in frozen:
            head_digest = head_exception_digest()
            frozen['headExceptionsSha256'] = head_digest
            frozen['headSupplementId'] = str(uuid.uuid4()) if head_digest else None
            changed = True
        if changed:
            with catalog_transaction(self.execution.conn):
                for drive_id in frozen['credentials']:
                    require_drive_for_binding(self.execution.conn, drive_id)
                self.execution.conn.execute('UPDATE job_run SET metadata_json=? WHERE id=?',
                                         (json.dumps(frozen), job['id']))
        return frozen

    def _context(self, root_id: str, frozen: dict, *, check_policy: bool = True) -> tuple[dict, dict]:
        root, drives = self.size_context(root_id)
        if (root['binding_version'] != frozen['bindingVersion']
            or {k: credential_digest(v) for k, v in drives.items()} != frozen['credentials']
            or digest(load_signing_key(AppPaths.STRM_KEY)) != frozen['signingKey']
            or agent_binding()[1] != frozen['agentBinding']
            or head_exception_digest() != frozen.get('headExceptionsSha256')):
            raise VideoSizeMaintenanceError('size_account_or_binding_changed')
        if frozen.get('automatic') and check_policy:
            policy = self.state.policy(root_id)
            if not policy['enabled'] or bool(policy['auto_publish']) != frozen['publish']:
                raise VideoSizeMaintenanceError('size_maintenance_policy_changed')
        return root, drives

    async def _prepare(self, job: dict, frozen: dict) -> dict | None:
        root, drives = self._context(job['target_id'], frozen)
        previous, base_pointer = await self._io(active_report)
        if frozen['publish']:
            await self._io(require_dynamic_relay, base_pointer)
        previous_binding = await self._io(publication_binding) if previous is not None else None
        policy = self.state.policy(root['id'])
        # An unpublished verified draft avoids re-reading 115 every 15 minutes
        # when collection is enabled but automatic publication is disabled.
        if policy['verified_generation']:
            draft = self.state.publication(generation=policy['verified_generation'])
            if draft and draft['state'] == 'verified':
                previous = await self._io(candidate_report, self.state.revision(draft))
                previous_binding = await self._io(publication_binding, self.state.revision(draft))
        if previous_binding is not None and previous_binding != agent_binding()[0]:
            raise VideoSizeMaintenanceError('size_agent_rebind_requires_review')
        if previous and (previous['root_id'] != root['id']
                         or previous['binding_version'] != root['binding_version']
                         or previous['account_context'] != frozen['credentials']):
            raise VideoSizeMaintenanceError('size_account_or_binding_changed')
        # Only missing_confirmed from a fresh complete local scan can retire an
        # old protected path. Unconfirmed disappearance remains a hard failure.
        status = CatalogQuery(self.execution.conn).root(root['id'])
        confirmed = set()
        if status['health'] == 'healthy' and status['is_fresh'] and previous:
            old_refs = {entry['ref'] for entry in previous['entries']}
            confirmed = {row[0] for row in self.execution.conn.execute(
                "SELECT path FROM media_asset WHERE root_id=? AND state='missing_confirmed'", (root['id'],),
            )} & old_refs
        key = load_signing_key(AppPaths.STRM_KEY)
        renew_refs = None
        if frozen.get('deliverySizeIntentIds'):
            refs = frozen.get('selectedRefs')
            if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) for ref in refs):
                raise VideoSizeMaintenanceError('size_delivery_targets_invalid')
            renew_refs = set(refs)
        plan = await self._io(plan_video_size_maintenance, Path(root['path']), key, set(drives),
                                       previous, now=utcnow(), renew_all=frozen['renewAll'],
                                       renew_refs=renew_refs,
                                       confirmed_retirements=confirmed)
        self.execution.checkpoint(job['id'])
        if not plan.selected_refs and not plan.retired_refs and previous:
            loaded = await self._io(active_report)
            active_state = self.execution.conn.execute(
                'SELECT state FROM video_size_publication WHERE root_id=? AND pointer_sha256=?',
                (root['id'], loaded[1]),
            ).fetchone()
            needs_confirmation = active_state is not None and active_state['state'] != 'confirmed'
            # A verified draft must still be activated when auto publication is
            # newly enabled, even if it needs no additional provider reads.
            if not frozen['publish'] or (loaded[0] == previous and not needs_confirmation):
                with catalog_transaction(self.execution.conn):
                    self.state.checked(root['id'])
                return None
        self.execution.jobs.progress(job['id'], 'asset_scan', '正在核验新增、变更或临期的视频大小', 1, 4)
        collected = None
        head_provenance = None
        if plan.selected_refs:
            clients: dict[str, Any] = {}

            async def listing(drive_id: str, parent: str):
                self.execution.checkpoint(job['id'])
                self._context(root['id'], frozen)
                return await clients[drive_id].list(parent, strict=True, fresh=True)

            async def progress(visited: int, total: int):
                self.execution.checkpoint(job['id'])
                self.execution.jobs.progress(job['id'], 'asset_scan', f'已核验 {visited}/{total} 个云端目录', 1, 4)

            if report_path(job['id']).exists():
                collected, collected_sha256 = await self._io(_immutable_report, job['id'])
                if (collected.get('job_id') != job['id']
                    or collected.get('root_id') != root['id']
                    or collected.get('binding_version') != root['binding_version']
                    or collected.get('account_context') != frozen['credentials']):
                    raise VideoSizeMaintenanceError('size_collection_context_changed')
            else:
                clients = {
                    k: make_drive_client(v, v.get('configs', {}), None)
                    for k, v in drives.items()
                }
                collected = await collect_video_sizes(Path(root['path']), key, set(drives), listing,
                                                      selected_refs=set(plan.selected_refs),
                                                      checkpoint=lambda: self.execution.checkpoint(job['id']),
                                                      progress=progress)
                collected.update(job_id=job['id'], root_id=root['id'], binding_version=root['binding_version'],
                                 account_context=frozen['credentials'], activated=False, media_writes=0, cloud_writes=0)
                # Keep the exact partial/failed collection report, not a relabeled
                # success report. Complete merged evidence lives in its bundle.
                await self._io(save_report, job['id'], collected)
                collected, collected_sha256 = await self._io(_immutable_report, job['id'])
            if collected.get('scope_complete') is not True and frozen.get('headExceptionsSha256'):
                supplement_id = frozen.get('headSupplementId')
                if not isinstance(supplement_id, str):
                    raise VideoSizeMaintenanceError('size_head_supplement_invalid')
                if report_path(supplement_id).exists():
                    stored, supplement_sha256 = await self._io(
                        _immutable_report, supplement_id,
                    )
                    supplement = _validate_head_supplement_record(
                        stored, job, frozen, collected_sha256,
                    )
                else:
                    self._context(root['id'], frozen)
                    self.execution.checkpoint(job['id'])
                    head_input = dict(collected)
                    head_input['agent_binding_digest'] = frozen['agentBinding']
                    supplement = await supplement_missing_sizes(
                        Path(root['path']), key, set(drives), head_input,
                        head_exception_path(),
                    )
                    self._context(root['id'], frozen)
                    self.execution.checkpoint(job['id'])
                    stored = _head_supplement_record(
                        job, frozen, collected_sha256, supplement,
                    )
                    await self._io(save_report, supplement_id, stored)
                    stored, supplement_sha256 = await self._io(
                        _immutable_report, supplement_id,
                    )
                    supplement = _validate_head_supplement_record(
                        stored, job, frozen, collected_sha256,
                    )
                collected = merge_head_supplement(
                    collected, supplement, now=utcnow(),
                )
                head_provenance = _head_provenance(
                    frozen, collected_sha256, supplement_sha256, supplement,
                )
        self._context(root['id'], frozen)
        self.execution.checkpoint(job['id'])
        report = merge_video_size_report(plan, collected, context={
            'root_id': root['id'], 'binding_version': root['binding_version'],
            'job_id': job['id'], 'account_context': frozen['credentials'],
        })
        report['agent_binding_digest'] = frozen['agentBinding']
        if head_provenance is not None:
            report['head_supplement'] = head_provenance
        validate_video_size_report(report)
        await self._io(validate_current_video_sizes, Path(root['path']), key, set(drives), report)
        binding, _ = agent_binding()
        relay = {'schema': 1, 'enabled': True, **binding,
                 **{k: report[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
        revision = await self._io(SizePublicationStore(evidence_path()).prepare, report, relay)
        with catalog_transaction(self.execution.conn):
            self.state.prepared(root['id'], job['id'], revision, report, base_pointer, publish=frozen['publish'])
            self.state.checked(root['id'], generation=revision.generation)
        return self.state.publication(job_id=job['id'])

    def _commit_validation(self, job: dict, frozen: dict, report: dict, *, check_policy: bool = True) -> None:
        """Own this thread's connection; never borrow the worker connection."""
        database = self._database
        conn = catalog_connection(database)
        try:
            root = CatalogStore(conn).root(job['target_id'])
            drives = {d['id']: d for d in CloudDriveRepo(conn).fetch_all() if d['kind'] == 'pan115'}
            if (root['binding_version'] != frozen['bindingVersion']
                or {k: credential_digest(v) for k, v in drives.items()} != frozen['credentials']
                or digest(load_signing_key(AppPaths.STRM_KEY)) != frozen['signingKey']
                or agent_binding()[1] != frozen['agentBinding']
                or report.get('agent_binding_digest') != frozen['agentBinding']
                or head_exception_digest() != frozen.get('headExceptionsSha256')):
                raise VideoSizeMaintenanceError('size_account_or_binding_changed')
            task = conn.execute('SELECT state,cancel_requested FROM job_run WHERE id=?', (job['id'],)).fetchone()
            if task is None or (check_policy and (task['cancel_requested'] or task['state'] != 'running')):
                raise VideoSizeMaintenanceError('size_maintenance_cancelled')
            if frozen.get('automatic') and check_policy:
                policy = VideoSizeState(conn).policy(root['id'])
                if not policy['enabled'] or bool(policy['auto_publish']) != frozen['publish']:
                    raise VideoSizeMaintenanceError('size_maintenance_policy_changed')
            with RootReader(Path(root['path'])) as reader:
                verify_binding(reader, root)
            now = utcnow().timestamp()
            if any(not observed - 300 <= now < expires for observed, expires in entry_validity(report).values()):
                raise VideoSizeMaintenanceError('size_evidence_expired')
            from app.services.drivemby_size_relay import SizePolicy
            binding, _ = agent_binding()
            relay = {'schema': 1, 'enabled': True, **binding,
                     **{k: report[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
            # Construction validates the relay projection without exposing its
            # plaintext Agent credential to AutoMedia. Relay independently
            # validates that credential and files before writing its ACK.
            SizePolicy(relay, Path(root['path']), Path('/unavailable-agent-identity'), AppPaths.STRM_KEY)
            _validate_head_provenance_files(report, job, frozen)
            validate_current_video_sizes(Path(root['path']), load_signing_key(AppPaths.STRM_KEY),
                                        set(drives), report)
        finally:
            conn.close()

    async def _publish(self, job: dict, frozen: dict, row: dict) -> None:
        revision = self.state.revision(row)
        report = await self._io(candidate_report, revision)
        current = await self._io(active_report)
        switching = current[1] != revision.pointer_sha256
        self._context(job['target_id'], frozen, check_policy=switching)
        if switching:
            self.execution.checkpoint(job['id'])
        if current[1] != revision.pointer_sha256:
            if row['state'] != 'prepared':
                raise VideoSizeMaintenanceError('size_publication_conflict')
            await self._io(require_dynamic_relay, row['base_pointer_sha256'])
            await self._io(SizePublicationStore(evidence_path()).activate, revision,
                                    row['base_pointer_sha256'],
                                    validate=lambda: self._commit_validation(job, frozen, report))
        if row['state'] == 'prepared':
            with catalog_transaction(self.execution.conn):
                self.state.mark(row['generation'], 'switched')
            refreshed = self.state.publication(generation=row['generation'])
            if refreshed is None:
                raise VideoSizeMaintenanceError('size_publication_missing')
            row = refreshed
        self._context(job['target_id'], frozen, check_policy=False)
        loaded = await self._io(load_size_publication, evidence_path(), 'evidence')
        if loaded.revision != revision:
            raise VideoSizeMaintenanceError('size_publication_conflict')
        await self._io(self._commit_validation, job, frozen, report, check_policy=False)
        ack = await self._io(confirmed_relay, revision, row['scope_count'], row['switched_at'])
        if not ack:
            if self.state.acknowledgements_expired(row):
                raise VideoSizeMaintenanceError('size_relay_confirmation_timeout')
            self.execution.jobs.finish(job['id'], 'waiting_retry', '清单已切换，等待大小保护服务确认加载',
                                     next_run_at=iso(utcnow() + timedelta(seconds=30)))
            raise _JobDeferred()
        from app.services.video_size_publication import publication_read_lock
        with publication_read_lock(evidence_path()):
            current = load_size_publication(evidence_path(), 'evidence')
            if (current.revision != revision
                or confirmed_relay(revision, row['scope_count'], row['switched_at']) is None):
                raise VideoSizeMaintenanceError('size_publication_confirmation_changed')
            with catalog_transaction(self.execution.conn):
                self.state.mark(row['generation'], 'confirmed')
                self.state.checked(job['target_id'], generation=row['generation'])
                if self.reconcile_confirmed is not None:
                    self.reconcile_confirmed(
                        job['id'], revision.generation, revision.bundle_sha256,
                        revision.pointer_sha256, report,
                    )
        self.execution.jobs.progress(job['id'], 'asset_publish',
                                   f'已发布 {row["scope_count"]} 个视频大小，两端加载一致；云端显示另行核验', 4, 4)

    async def execute(self, job: dict) -> None:
        self._database = next(row[2] for row in self.execution.conn.execute('PRAGMA database_list') if row[1] == 'main')
        if not self._database:
            raise VideoSizeMaintenanceError('size_requires_file_database')
        try:
            pending = self.state.pending(job['target_id'])
            if pending and pending['job_id'] != job['id']:
                owner = self.execution.conn.execute('SELECT state FROM job_run WHERE id=?', (pending['job_id'],)).fetchone()
                if owner and owner['state'] in ACTIVE_STATES:
                    self.execution.jobs.finish(job['id'], 'waiting_retry', '等待当前大小发布恢复完成',
                                             next_run_at=iso(utcnow() + timedelta(seconds=30)))
                    raise _JobDeferred()
                # A terminal/missing owner cannot leave the unique pending slot
                # occupied forever. Keep its immutable proof and active pointer;
                # the new intent revalidates and republishes if required.
                with catalog_transaction(self.execution.conn):
                    self.state.mark(pending['generation'], 'failed', error='size_publication_owner_lost')
            frozen = self._freeze(job)
            row = self.state.publication(job_id=job['id'])
            self._context(job['target_id'], frozen, check_policy=row is None or row['state'] == 'prepared')
            if row is None:
                row = await self._prepare(job, frozen)
            if row is None:
                self.execution.jobs.progress(job['id'], 'asset_publish', '现有大小证据仍有效，无需读取 115 或重新发布', 4, 4)
                return
            if row['state'] == 'verified':
                self.execution.jobs.progress(job['id'], 'asset_publish', '大小已核验；自动发布关闭，保留待发布结果', 4, 4)
                return
            if row['state'] == 'confirmed':
                return
            if row['state'] not in {'prepared', 'switched'}:
                raise VideoSizeMaintenanceError('size_publication_requires_review')
            await self._publish(job, frozen, row)
        except _JobDeferred:
            raise
        except _CancelledAtCheckpoint:
            with catalog_transaction(self.execution.conn):
                row = self.state.publication(job_id=job['id'])
                if row and row['state'] == 'prepared':
                    self.state.mark(row['generation'], 'failed', error='size_maintenance_cancelled')
            raise
        except (Pan115CircuitOpenError, Pan115RiskError, Pan115TransientError) as exc:
            hint = getattr(exc, 'retry_after', None)
            delay = max(60, int(hint or 0), min(900, 60 * 2 ** min(job['attempt_count'], 4)))
            code = 'size_provider_wait'
            with catalog_transaction(self.execution.conn):
                self.state.checked(job['target_id'], error=code)
            if job['attempt_count'] < 4 and delay <= 86400:
                self.execution.jobs.finish(job['id'], 'waiting_retry', '云盘请求保护中，稍后继续只读核验',
                                         next_run_at=iso(utcnow() + timedelta(seconds=delay)))
                raise _JobDeferred() from None
            raise VideoSizeMaintenanceError(code) from None
        except Exception as exc:
            code = error_code(exc)
            if code == 'size_publication_busy' and job['attempt_count'] < 40:
                self.execution.jobs.finish(job['id'], 'waiting_retry', '等待当前 Agent 同步结束后发布大小证据',
                                         next_run_at=iso(utcnow() + timedelta(seconds=30)))
                raise _JobDeferred() from None
            with catalog_transaction(self.execution.conn):
                self.state.checked(job['target_id'], error=code)
                row = self.state.publication(job_id=job['id'])
                if row and row['state'] in {'prepared', 'switched'}:
                    self.state.mark(row['generation'], 'failed', error=code)
            raise VideoSizeMaintenanceError(code) from None

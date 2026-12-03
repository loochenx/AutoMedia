"""Durable suite transactions and fenced Docker-controller handover.

Only the fixed deployment and immutable release catalog can select images.
The executor survives replacement of the controller that launched it.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from uuid import UUID, uuid4

from app.contracts.system_updates import MANAGED_UPDATE_SERVICES, SystemUpdateStatus, UpdateStep
from app.version import image_version
from agent_group import AGENT_NAME, RELAY_NAME, AgentGroup
from nas_release import Release, validate_image_role
from release_catalog import Catalog, IMAGE_ID, ROLE_SERVICE, SUITE, catalog_name, freeze_images
from suite_probe import cleanup_probes, probe_suite

CONTROLLER = 'automedia-update-controller'
NAMES = {'automedia': 'automedia', 'drivemby-size-relay': RELAY_NAME, 'update-controller': CONTROLLER}


def validate_plan(plan: dict, batch: Path):
    if (plan.get('schema') != 2 or str(UUID(plan['id'])) != batch.name
            or not re.fullmatch(r'[a-f0-9]{32}', plan.get('token', ''))
            or set(plan.get('images', {})) != {'normal', 'hold', 'relay', 'updater'}
            or set(plan.get('previous', {})) != set(SUITE)):
        raise ValueError('suite_plan_invalid')
    Catalog.parse(json.dumps(plan['catalog']).encode())
    for value in [*plan['images'].values(), *plan['previous'].values(), plan['executorImage']]:
        if not IMAGE_ID.fullmatch(value):
            raise ValueError('suite_image_invalid')
    if plan['executorName'] != catalog_name(batch):
        raise ValueError('suite_executor_name_invalid')
    if not set(plan['selected']) <= {*SUITE, 'pansou', 'drivemby-agent'}:
        raise ValueError('suite_selection_invalid')
    if 'agentIdentity' in plan or 'agentContainer' in plan:
        if any(not re.fullmatch(r'[a-f0-9]{64}', plan.get(key, '')) for key in ('agentIdentity','agentContainer')):
            raise ValueError('suite_agent_fence_invalid')
    if plan.get('previousRecovery') is not None:
        previous = plan['previousRecovery']
        if (not isinstance(previous, dict) or set(previous) != {'image', 'catalog'}
                or not isinstance(previous['image'], str) or not IMAGE_ID.fullmatch(previous['image'])):
            raise ValueError('suite_previous_recovery_invalid')
        Catalog.parse(json.dumps(previous['catalog']).encode())
    return plan


def executor_arguments(owner, name, label):
    """Fixed helper privileges inherited only from the installed controller."""
    # Mounts and Docker group come only from the existing fixed controller.
    current = owner.docker.inspect(CONTROLLER)
    mounts = {mount['Destination']: mount for mount in current['Mounts'] if mount['Type'] == 'bind'}
    required = {str(owner.root), str(owner.work), '/var/run/docker.sock', '/registry'}
    if set(mounts) != required:
        raise RuntimeError('executor_mount_contract_invalid')
    arguments = ['run', '-d', '--name', name, '--label', label,
                 '--restart', 'unless-stopped', '--network', 'bridge', '--user', '1000:1001',
                 '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                 '--memory', '256m', '--cpus', '1', '--pids-limit', '128',
                 '--tmpfs', '/tmp:size=32m,mode=1777', '--tmpfs', '/data:size=1m,mode=0700']
    for group in current['HostConfig'].get('GroupAdd') or []:
        if not str(group).isdigit():
            raise RuntimeError('executor_group_invalid')
        arguments += ['--group-add', str(group)]
    for target in sorted(required):
        mount = mounts[target]
        if target != '/registry' and (mount['Source'] != target or not mount['RW']):
            raise RuntimeError('executor_mount_contract_invalid')
        if target == '/registry' and (mount['Source'] != str(owner.work / 'registry') or mount['RW']):
            raise RuntimeError('executor_registry_mount_invalid')
        arguments += ['-v', mount['Source'] + ':' + target + (':ro' if not mount['RW'] else '')]
    return arguments


class SuiteUpdate:
    def __init__(self, owner, identifier=None):
        self.owner = owner
        identifier = identifier or (str(owner.status.run.id) if owner.status.run else None)
        self.batch = owner.private / str(UUID(identifier)) if identifier else None
        self.plan = None
        self.owner_lock = None
        self.beat_stop = threading.Event()
        self.beat_thread = None

    def save(self):
        from system_update_controller import atomic_json
        validate_plan(self.plan, self.batch)
        atomic_json(self.batch / 'plan.json', self.plan)
        self.owner.persist()

    def load(self):
        raw = (self.batch / 'plan.json').read_bytes()
        if len(raw) > 131072:
            raise ValueError('suite_plan_oversize')
        self.plan = validate_plan(json.loads(raw), self.batch)
        return self.plan

    def step(self, service, state, message=''):
        for step in self.owner.status.run.steps:
            if step.service == service:
                step.state, step.message = state, message
        self.owner.persist()

    def start_beat(self):
        def beat():
            while not self.beat_stop.wait(10):
                self.owner.heartbeat()
        self.beat_thread = threading.Thread(target=beat, daemon=True)
        self.beat_thread.start()

    def pause_writes(self):
        self.beat_stop.set()
        if self.beat_thread:
            self.beat_thread.join(timeout=15)
        with self.owner.guard:
            self.owner.passive.set()

    def reload_owner(self):
        self.owner.state = json.loads(self.owner.state_path.read_bytes())
        self.owner.status = SystemUpdateStatus.model_validate(self.owner.state['status'])

    def previous_recovery(self, normal_image: str):
        previous_recovery = None
        try:
            raw = (self.owner.private / 'installed-release.json').read_bytes()
            if len(raw) > 65536:
                raise ValueError('installed_release_oversize')
            installed = json.loads(raw)
            previous_catalog = Catalog.parse(json.dumps(installed['catalog']).encode())
            old_hold = installed['images']['hold']
            if not IMAGE_ID.fullmatch(old_hold):
                raise ValueError('installed_recovery_image_invalid')
            if installed['images']['normal'] == normal_image:
                previous_recovery = {'image': old_hold, 'catalog': previous_catalog.payload()}
        except FileNotFoundError:
            pass
        except ValueError as error:
            # An obsolete registry record cannot authorize cleanup of an old image.
            if str(error) != 'catalog_image_not_allowed':
                raise
        return previous_recovery

    def prepare(self, selected, *, bootstrap=False):
        if not set(selected) <= MANAGED_UPDATE_SERVICES:
            raise ValueError('unavailable_update_target')
        owner = self.owner
        catalog = owner.catalog
        if catalog is None:
            raise RuntimeError('suite_catalog_missing')
        if not set(ROLE_SERVICE) <= set(catalog.images):
            raise RuntimeError('suite_catalog_requires_nas_topology_migration')
        owner.phase('validating', '冻结自建套件')
        # refresh/bootstrap already pulled this immutable set. Recheck local
        # identities without another registry round trip for every image.
        images = freeze_images(owner.docker, catalog, pull=False)
        self.service_alias('drivemby-size-relay')
        self.service_alias('update-controller')
        previous = {name: owner.docker.inspect(container)['Image'] for name, container in NAMES.items()}
        previous_recovery = self.previous_recovery(previous['automedia'])
        official = {}
        for service, reference in [('pansou', 'ghcr.io/fish2018/pansou-web:latest')]:
            if service in selected:
                official[service] = owner.docker.image(reference)['Id']
        self.batch.mkdir(mode=0o700, exist_ok=bootstrap)
        self.plan = {'schema': 2, 'id': self.batch.name, 'token': uuid4().hex,
                     'catalog': catalog.payload(), 'images': images, 'previous': previous,
                     'previousRecovery': previous_recovery,
                     'selected': list(selected), 'official': official, 'phase': 'prepared',
                     'executorName': catalog_name(self.batch), 'executorImage': images['updater'] if bootstrap else previous['update-controller'],
                     'bootstrap': bootstrap, 'committed': False, 'restored': False,
                     'agentIdentity': AgentGroup(owner.docker, owner.phase).identity(),
                     'agentContainer': owner.docker.inspect(AGENT_NAME)['Id'],
                     'deployment': {name: hashlib.sha256((owner.root/name).read_bytes()).hexdigest() for name in ('.env','docker-compose.yml')}}
        owner.status.run.targetVersion = image_version(owner.docker.image(images['normal'])) or '未标注版本'
        owner.status.run.services = list(selected)
        owner.status.run.steps = [UpdateStep(service=name) for name in selected]
        owner.state['transaction'] = {'kind': 'suite', 'id': self.batch.name, 'component': None, 'deferred': []}
        self.save()
        return self.plan

    def delegate(self, selected):
        owner = self.owner
        self.prepare(selected)
        if all(self.plan['previous'][service] == self.plan['images'][role] for role, service in ROLE_SERVICE.items()):
            for service in SUITE:
                self.step(service, 'skipped', '已是当前套件版本')
            self.plan.update(committed=True, phase='committed')
            self.save()
            owner.suite_mode = True
            self.finish_remaining()
            return
        owner.phase('handing_over', '准备临时执行器，交接整套更新任务')
        try:
            self.launch_executor()
            self.wait_executor()
        except Exception:
            self.remove_executor()
            owner.state['transaction'] = None
            self.plan['phase'] = 'failed'
            self.save()
            raise
        with owner.guard:
            owner.passive.set()

    def launch_executor(self):
        owner = self.owner
        name = self.plan['executorName']
        arguments = executor_arguments(owner, name, 'automedia.update.executor=' + self.batch.name)
        arguments += [self.plan['executorImage'], '--root', str(owner.root), '--work', str(owner.work),
                      '--media', str(owner.media), '--executor', self.batch.name, '--token', self.plan['token']]
        owner.docker.call(*arguments)

    def wait_executor(self):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            metadata = self.owner.docker.inspect(self.plan['executorName'])
            try:
                ready = json.loads((self.batch / 'executor-ready.json').read_bytes())
                started = datetime.fromisoformat(metadata['State']['StartedAt'].replace('Z', '+00:00'))
                age = (datetime.now(timezone.utc) - started).total_seconds()
                if (metadata['State']['Running'] and age >= 10 and ready == {
                        'id': metadata['Id'], 'image': self.plan['executorImage'], 'token': self.plan['token'], 'started': metadata['State']['StartedAt']}):
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(.5)
        raise RuntimeError('executor_did_not_start')

    def _wait_lock(self, lock):
        deadline = time.monotonic() + 120
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('executor_release_lock_timeout') from None
                self.owner.heartbeat()
                time.sleep(.5)

    @contextmanager
    def execution_locks(self):
        root_lock = (self.owner.root / '.release.lock').open('a')
        try:
            self._wait_lock(root_lock)
        except BaseException:
            root_lock.close()
            raise
        try:
            from compose_file import recover
            recover(self.owner.root)
            self.load()
            if not self.plan.get('nextImage') and self.plan['phase'] not in {'controller_started', 'awaiting_owner', 'committed', 'recovery_failed'}:
                self.owner_lock = (self.owner.private / '.controller.lock').open('a')
                self._wait_lock(self.owner_lock)
            yield
        finally:
            if self.owner_lock:
                self.owner_lock.close()
                self.owner_lock = None
            root_lock.close()

    def execute(self, token):
        from system_update_controller import atomic_json
        self.load()
        if token != self.plan['token']:
            raise ValueError('executor_token_invalid')
        owner = self.owner
        owner.instance_health = True
        owner.passive.set()
        metadata = owner.docker.inspect(self.plan['executorName'])
        if (metadata['Image'] != self.plan['executorImage'] or
                (metadata['Config'].get('Labels') or {}).get('automedia.update.executor') != self.batch.name):
            raise RuntimeError('executor_identity_invalid')
        atomic_json(self.batch / 'executor-ready.json', {'id': metadata['Id'], 'image': metadata['Image'], 'token': token, 'started': metadata['State']['StartedAt']})
        self.start_beat()
        try:
            with self.execution_locks():
                self.reload_owner()
                owner.passive.clear()
                owner.suite_mode = True
                if self.plan['phase'] == 'recovery_failed':
                    owner.status.available = False
                    owner.status.reason = '套件恢复未完成，请检查更新执行器日志后恢复'
                    owner.persist()
                    while not self.beat_stop.wait(10):
                        owner.heartbeat()
                    return
                if self.plan['committed']:
                    self.pause_writes()
                    owner.docker.call('update', '--restart=no', self.plan['executorName'])
                    return
                try:
                    self.run_stages()
                except Exception as error:
                    import traceback
                    with (self.batch / 'failure.log').open('a') as output:
                        traceback.print_exc(file=output)
                    if self.plan['committed']:
                        # The new owner finishes cleanup after commit. A late
                        # executor error must never downgrade the accepted set.
                        self.pause_writes()
                        return
                    owner.record_failure(error)
                    self.require_daemon()
                    self.recover_bundle()
        finally:
            self.pause_writes()

    def require_daemon(self):
        try:
            self.owner.docker.call('info', '--format', '{{.ID}}', timeout=5)
        except (OSError, subprocess.SubprocessError):
            # Retain the last durable stage. Docker restarts this executor; it
            # restores the interrupted stage after the daemon is reachable.
            raise SystemExit(75) from None

    def run_stages(self):
        owner = self.owner
        self.verify_deployment()
        phase = self.plan['phase']
        if phase in {'main_started', 'relay_started', 'recovering'}:
            owner.record_failure(RuntimeError('update_interrupted'))
            self.recover_bundle()
            return
        if phase == 'prepared':
            owner.phase('validating', '验证候选中继、网络权限和控制器协议')
            probe_suite(owner, self.plan['images'], self.batch)
            self.plan['phase'] = 'preflight_done'
            self.save()
        if self.plan['phase'] == 'preflight_done':
            self.plan['phase'] = 'main_started'
            self.save()
            self.step('automedia', 'running')
            child = self.batch / 'main'
            child.mkdir()
            owner.update_automedia(child, pinned=self.plan['images'])
            self.step('automedia', 'succeeded')
            self.plan['phase'] = 'main_done'
            self.save()
        if self.plan['phase'] == 'main_done':
            owner.wait_idle()
            self.plan['phase'] = 'relay_started'
            self.save()
            self.step('drivemby-size-relay', 'running')
            self.switch_relay(self.plan['images']['relay'])
            self.step('drivemby-size-relay', 'succeeded')
            self.plan['phase'] = 'relay_done'
            self.save()
        if self.plan['phase'] in {'relay_done', 'controller_started', 'awaiting_owner'}:
            self.handover(self.plan['images']['updater'])

    def verify_deployment(self):
        expected = self.plan.get('deployment')
        if expected and any(hashlib.sha256((self.owner.root/name).read_bytes()).hexdigest() != digest for name,digest in expected.items()):
            raise RuntimeError('suite_deployment_changed')

    def service_alias(self, service):
        from compose_file import load, regular
        config = load(regular(self.owner.root / 'docker-compose.yml'))
        alias = config['services'][service].get('image')
        if isinstance(alias, str) and '$' in alias:
            raw = self.owner.docker.call(
                'compose', '--project-name', 'automedia', '--project-directory', str(self.owner.root),
                '--env-file', str(self.owner.root / '.env'), '-f', str(self.owner.root / 'docker-compose.yml'),
                'config', '--format', 'json', capture=True, max_bytes=2 * 1024 * 1024,
            )
            config = json.loads(raw)
            alias = config['services'][service].get('image')
        prefix = 'automedia-relay' if service == 'drivemby-size-relay' else 'automedia-updater'
        if not isinstance(alias, str) or not re.fullmatch(re.escape(prefix) + r':[A-Za-z0-9._-]+', alias):
            raise ValueError('suite_local_alias_invalid')
        return alias

    def retag(self, service, image):
        self.verify_deployment()
        self.owner.docker.call('tag', image, self.service_alias(service))

    def switch_relay(self, image):
        from system_update_controller import atomic_json
        owner = self.owner
        group = AgentGroup(owner.docker, owner.phase)
        expected = group.identity()
        agent_id = owner.docker.inspect(AGENT_NAME)['Id']
        if (self.plan.get('agentIdentity',expected) != expected
                or self.plan.get('agentContainer',agent_id) != agent_id):
            raise RuntimeError('suite_agent_changed_since_preparation')
        self.retag('drivemby-size-relay', image)
        current = owner.docker.inspect(RELAY_NAME)
        if current['Image'] == image and current.get('State', {}).get('Running'):
            group.ready(expected)
            return
        override = self.batch / 'relay.json'
        atomic_json(override, {'services': {'drivemby-size-relay': {'image': image, 'pull_policy': 'never'}}})
        owner.phase('restarting', '更新大小中继并核对 Agent 身份和大小证据')
        owner.docker.compose('up', '-d', '--no-build', '--no-deps', '--force-recreate', '--pull', 'never', 'drivemby-size-relay', override=override)
        group.ready(expected)
        if owner.docker.inspect(AGENT_NAME)['Id'] != agent_id or owner.docker.inspect(RELAY_NAME)['Image'] != image:
            raise RuntimeError('relay_switch_identity_mismatch')

    def handover(self, image):
        from system_update_controller import atomic_json
        owner = self.owner
        owner.phase('handing_over', '替换更新控制器，等待新实例确认接管')
        self.step('update-controller', 'running')
        command = ['--root', str(owner.root), '--work', str(owner.work), '--media', str(owner.media),
                   '--candidate', self.batch.name, '--token', self.plan['token']]
        try:
            current = owner.docker.inspect(CONTROLLER)
        except subprocess.CalledProcessError:
            current = None
        # A crash can occur after the durable checkpoint but before Compose
        # replaces the old instance. Recovery may target the same image as
        # that old instance; its command still belongs to another batch.
        matching = (current is not None and current['Image'] == image
                    and current['State']['Running'] and current['Config'].get('Cmd') == command)
        if self.plan['phase'] not in {'controller_started', 'awaiting_owner'} or self.plan.get('nextImage') != image or not matching:
            self.plan.update(phase='controller_started', nextImage=image, expectedContainer=None)
            self.save()
            override = self.batch / 'controller.json'
            atomic_json(override, {'services': {'update-controller': {
                'image': image, 'pull_policy': 'never',
                'command': command,
            }}})
            self.retag('update-controller', image)
            owner.docker.compose('up', '-d', '--no-build', '--no-deps', '--force-recreate', '--pull', 'never', 'update-controller', override=override)
        metadata = owner.docker.inspect(CONTROLLER)
        if metadata['Image'] != image:
            raise RuntimeError('controller_image_mismatch')
        self.plan['expectedContainer'] = metadata['Id']
        self.save()
        self.wait_ack('candidate-ready.json')
        self.plan['phase'] = 'awaiting_owner'
        self.save()
        if self.owner_lock:
            self.owner_lock.close()
            self.owner_lock = None
        self.wait_ack('owner-ack.json')
        # The new owner cannot publish or consume until this durable commit and
        # the release lock are both visible. Stop this writer before yielding.
        self.plan.update(phase='committed', committed=True)
        self.save()
        self.step('update-controller', 'recovered' if self.plan['restored'] else 'succeeded')
        self.pause_writes()
        owner.docker.call('update', '--restart=no', self.plan['executorName'])

    def wait_ack(self, filename):
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                ack = json.loads((self.batch / filename).read_bytes())
                current = self.owner.docker.inspect(CONTROLLER)
                if (ack == {'id': self.plan['expectedContainer'], 'image': self.plan['nextImage'], 'token': self.plan['token'], 'started': current['State']['StartedAt']}
                        and current['Id'] == ack['id'] and current['Image'] == ack['image'] and current['State']['Running']):
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(.5)
        raise RuntimeError('controller_instance_ack_timeout')

    def candidate_gate(self, identifier, token):
        """No shared-state writes until a matching instance owns both fences."""
        from system_update_controller import atomic_json
        owner = self.owner
        while True:
            state = json.loads(owner.state_path.read_bytes()) if owner.state_path.exists() else owner.state
            transaction = state.get('transaction') or {}
            if transaction.get('kind') != 'suite':
                owner.state = state
                owner.status = SystemUpdateStatus.model_validate(state.get('status', {'available': True}))
                owner.passive.clear()
                return None
            owner.passive.set()
            owner.heartbeat()
            if identifier != transaction['id']:
                pending = SuiteUpdate(owner, transaction['id'])
                pending.load()
                if pending.plan['committed'] and owner.docker.inspect(CONTROLLER)['Image'] == pending.plan.get('nextImage'):
                    identifier, token = transaction['id'], pending.plan['token']
                else:
                    time.sleep(2)
                    continue
            self.batch = owner.private / str(UUID(identifier))
            self.load()
            if token != self.plan['token']:
                raise RuntimeError('candidate_token_invalid')
            current = owner.docker.inspect(CONTROLLER)
            if current['Image'] != self.plan.get('nextImage'):
                raise RuntimeError('candidate_image_invalid')
            ack = {'id': current['Id'], 'image': current['Image'], 'token': token, 'started': current['State']['StartedAt']}
            atomic_json(self.batch / 'candidate-ready.json', ack)
            lock = (owner.private / '.controller.lock').open('a')
            fcntl.flock(lock, fcntl.LOCK_EX)
            atomic_json(self.batch / 'owner-ack.json', ack)
            while True:
                self.load()
                owner.heartbeat()
                if self.plan['committed']:
                    break
                time.sleep(.5)
            # The executor still owns .release.lock through its final commit.
            with (owner.root / '.release.lock').open('a') as release_lock:
                fcntl.flock(release_lock, fcntl.LOCK_EX)
                self.reload_owner()
            owner.passive.clear()
            return lock

    def recover_bundle(self):
        owner = self.owner
        owner.phase('recovering', '套件尚未提交，恢复兼容服务并保留当前数据')
        self.plan.update(phase='recovering', restored=True)
        self.save()
        cleanup_probes(owner.docker, self.batch)
        try:
            main = self.batch / 'main/backup'
            if (main / 'state.json').exists():
                state = json.loads((main / 'state.json').read_bytes())
                if state.get('switch_started') or state.get('stop_started') or (state.get('backup_started') and not state.get('verified')):
                    Release(main).recover()
            self.switch_relay(self.plan['previous']['drivemby-size-relay'])
            for service in ('automedia', 'drivemby-size-relay'):
                self.step(service, 'recovered', '沿用当前数据')
            self.owner.save_transaction(None)
            if self.plan.get('legacyProtocol') == 1:
                self.restore_legacy()
            else:
                self.handover(self.plan['previous']['update-controller'])
        except Exception:
            self.require_daemon()
            self.plan['phase'] = 'recovery_failed'
            owner.status.available = False
            owner.status.reason = '套件恢复失败，已停止后续更新并保留现场'
            self.save()
            raise

    def restore_legacy(self):
        from system_update_controller import atomic_json, now
        from nas_update_install import atomic_bytes
        owner = self.owner
        # The v1 daemon cannot parse v2 journal/status fields. Only its executor
        # state is restored; production data and delivery history stay current.
        legacy = json.loads((self.batch / 'legacy-state.json').read_bytes())
        legacy['transaction'] = None
        legacy['handled'] = [*legacy.get('handled', []), self.batch.name][-100:]
        legacy['status']['run'] = {'id': self.batch.name, 'phase': 'failed', 'services': ['automedia'],
                                  'startedAt': owner.status.run.startedAt.isoformat(), 'finishedAt': now().isoformat(),
                                  'message': '套件初始化失败，已恢复原更新控制器并保留当前数据'}
        for name in ('.env', 'docker-compose.yml'):
            atomic_bytes(owner.root / name, (self.batch / ('legacy-' + name)).read_bytes())
        template = self.batch / 'legacy-template.yml'
        if template.exists():
            atomic_bytes(owner.root / 'deploy/automedia-runtime.compose.yml', template.read_bytes())
        self.plan['phase'] = 'failed'
        self.save()
        self.pause_writes()
        atomic_json(owner.state_path, legacy)
        atomic_json(owner.channel / 'status/current.json', {'protocol': 1, 'heartbeatAt': now().isoformat(), 'status': legacy['status']}, mode=0o644)
        if self.owner_lock:
            self.owner_lock.close()
            self.owner_lock = None
        override = self.batch / 'legacy-controller.json'
        atomic_json(override, {'services': {'update-controller': {'image': self.plan['previous']['update-controller'], 'pull_policy': 'never', 'command': []}}})
        owner.docker.compose('up', '-d', '--no-build', '--no-deps', '--force-recreate', '--pull', 'never', 'update-controller', override=override)
        owner.docker.call('update', '--restart=no', self.plan['executorName'])

    def resume_committed(self):
        self.load()
        if not self.plan['committed']:
            raise RuntimeError('suite_handover_not_committed')
        self.owner.suite_mode = True
        self.owner.catalog = Catalog.parse(json.dumps(self.plan['catalog']).encode())
        self.owner.catalog_error = None
        self.owner.state['catalogSnapshot'] = {'catalog': self.plan['catalog'], 'error': None}
        # Rolling upgrades may arrive from an executor that projected commit IDs.
        # Use this batch's frozen image, never a newer release pointer.
        self.owner.status.run.targetVersion = image_version(self.owner.docker.image(self.plan['images']['normal'])) or '未标注版本'
        with self.owner.exclusive():
            self.finish_remaining()

    def finish_remaining(self):
        from system_update_controller import atomic_json
        owner = self.owner
        failed = self.plan['restored']
        if not failed:
            # Commit the set before independent official updates. Never roll it
            # back because an upstream source is temporarily unavailable.
            for role, service in ROLE_SERVICE.items():
                if owner.docker.inspect(NAMES[service])['Image'] != self.plan['images'][role]:
                    raise RuntimeError('committed_suite_digest_mismatch')
            # An older trusted executor may have prepared this rolling upgrade.
            # Freeze its installed recovery record before replacing the record.
            if 'previousRecovery' not in self.plan:
                self.plan['previousRecovery'] = self.previous_recovery(self.plan['previous']['automedia'])
                self.save()
            atomic_json(owner.private / 'installed-release.json', {'schema': 2, 'id': self.batch.name,
                        'catalog': self.plan['catalog'], 'images': self.plan['images']})
            for service in ('drivemby-agent', 'pansou'):
                if service not in self.plan['selected']:
                    continue
                current = next(step for step in owner.status.run.steps if step.service == service)
                pending = owner.current_transaction()
                pending_service = ('drivemby-agent' if pending.get('kind') == 'agent' else 'pansou') if pending else None
                if current.state in {'succeeded', 'skipped', 'recovered', 'failed'} and pending_service != service:
                    failed |= current.state not in {'succeeded', 'skipped'}
                    continue
                child = self.batch / service
                child.mkdir(exist_ok=True)
                try:
                    # A crash while an official step was active restores that
                    # component instead of repeating its potentially partial work.
                    component = owner.current_transaction()
                    if component:
                        if component.get('verified'):
                            owner.cleanup(child, [component['previous']])
                            self.step(service, 'succeeded')
                        else:
                            owner.record_failure(RuntimeError('update_interrupted'))
                            owner.recover_transaction(child)
                            owner.status.available = True
                            owner.status.reason = None
                            self.step(service, 'recovered', '执行被中断，已恢复原版本')
                            failed = True
                        continue
                    if service == 'drivemby-agent':
                        if current.state == 'running':
                            self.step(service, 'failed', '旧 Agent 更新被中断，已保留恢复材料')
                            failed = True
                        else:
                            self.step(service, 'skipped', 'Agent 使用自身更新')
                    else:
                        self.step(service, 'running')
                        owner.last_recovery = False
                        owner.update_pansou(child, pinned=self.plan['official'][service])
                        self.step(service, 'succeeded')
                except Exception as error:
                    failure = owner.record_failure(error)
                    self.step(service, 'recovered' if owner.last_recovery and not owner.current_transaction() else 'failed', failure.message if failure else '组件更新未完成')
                    failed = True
                    if owner.current_transaction():
                        owner.status.available = False
                        owner.status.reason = '上游恢复未完成，已停止后续更新'
                        owner.finish(False, '上游恢复未完成，已停止后续更新并保留现场')
                        return
        else:
            for step in owner.status.run.steps:
                if step.state == 'pending':
                    step.state = 'skipped'
        self.remove_executor()
        if not self.plan['restored']:
            self.clean_deferred()
        owner.suite_mode = False
        owner.state['transaction'] = None
        owner.refresh(pull=False)
        owner.finish(not failed, '整套更新完成并通过验收' if not failed else '请查看分项结果，当前数据已保留')
        if not failed:
            shutil.rmtree(self.batch)
        else:
            self.plan['phase'] = 'failed'
            self.save()

    def clean_deferred(self):
        owner = self.owner
        owner.phase('cleaning', '清理已验收套件的临时备份与旧镜像')
        catalog = Catalog.parse(json.dumps(self.plan['catalog']).encode())
        hold = self.plan['images']['hold']
        try:
            metadata = owner.docker.image(hold)
        except subprocess.CalledProcessError:
            # Restore only the frozen release digest; never follow latest here.
            owner.docker.call('pull', catalog.images['hold'])
            metadata = owner.docker.image(catalog.images['hold'])
        catalog.validate_image('hold', metadata)
        validate_image_role(metadata, hold=True)
        if metadata['Id'] != hold:
            raise ValueError('retained_recovery_digest_changed')
        if not self.plan.get('sourceCleaned'):
            from image_deployment import clean_deployment
            owner.state['sourceCleanup'] = clean_deployment(
                owner, [self.plan['images']['normal'], self.plan['previous']['automedia']], apply=True)
            self.plan['sourceCleaned'] = True
            self.save()
        deferred = (owner.state.get('transaction') or {}).get('deferred', [])
        images = {self.plan['previous'][service] for service in SUITE}
        previous = self.plan.get('previousRecovery')
        if previous and previous['image'] != hold:
            try:
                prior_metadata = owner.docker.image(previous['image'])
                Catalog.parse(json.dumps(previous['catalog']).encode()).validate_image('hold', prior_metadata)
                validate_image_role(prior_metadata, hold=True)
                images.add(previous['image'])
            except (ValueError, RuntimeError, subprocess.CalledProcessError):
                # Missing or externally replaced material is not ours to delete.
                pass
        for record in deferred:
            path = Path(record['batch'])
            if not path.is_relative_to(self.batch) or path == self.batch or path.is_symlink():
                raise ValueError('suite_cleanup_path_invalid')
            images.update(record['images'])
            if path.exists():
                shutil.rmtree(path)
        current = {owner.docker.inspect(name)['Image'] for name in NAMES.values()}
        for image in images - current - {hold}:
            try:
                if not owner.docker.call('ps', '-aq', '--filter', 'ancestor=' + image, capture=True).strip():
                    owner.docker.call('image', 'rm', image)
            except (OSError, subprocess.SubprocessError):
                pass

    def retry_failed(self):
        self.load()
        if self.plan['phase'] != 'recovery_failed':
            raise ValueError('suite_is_not_waiting_for_recovery')
        metadata = self.owner.docker.inspect(self.plan['executorName'])
        if ((metadata['Config'].get('Labels') or {}).get('automedia.update.executor') != self.batch.name
                or metadata['Image'] != self.plan['executorImage']):
            raise RuntimeError('recovery_executor_identity_invalid')
        self.owner.docker.call('stop', self.plan['executorName'])
        with self.owner.exclusive():
            self.reload_owner()
            if (self.owner.state.get('transaction') or {}).get('id') != self.batch.name:
                raise ValueError('recovery_journal_changed')
            self.plan['phase'] = 'recovering'
            self.owner.phase('recovering', '按原冻结镜像重试恢复，不覆盖当前数据')
            self.save()
            self.owner.docker.call('update', '--restart=unless-stopped', self.plan['executorName'])
            self.owner.docker.call('start', self.plan['executorName'])

    def remove_executor(self):
        try:
            metadata = self.owner.docker.inspect(self.plan['executorName'])
        except (OSError, subprocess.CalledProcessError):
            return
        if (metadata['Config'].get('Labels') or {}).get('automedia.update.executor') != self.batch.name:
            raise RuntimeError('executor_cleanup_owner_mismatch')
        self.owner.docker.call('update', '--restart=no', self.plan['executorName'])
        self.owner.docker.call('rm', '-f', self.plan['executorName'])

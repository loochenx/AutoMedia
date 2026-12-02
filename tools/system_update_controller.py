"""Single-owner updater, run outside AutoMedia with exclusive Docker access.

API requests contain only an operation and fixed service IDs. Deployment paths,
registries and subprocess arguments are owned by this controller, never clients.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from app.contracts.system_updates import (
    ACTIVE_UPDATE_PHASES, MANAGED_UPDATE_SERVICES, SystemUpdateStatus, UpdateComponent, UpdateEnvelope,
    UpdatePolicyMetadata, UpdateRequest, UpdateRun, UpdateRunDetails, UpdateStep,
)
from app.update_channel import read_channel_file
from app.version import image_version, official_image_version
from nas_release import Release, ReleaseBusy, prepare, validate_image_role
from release_bundle import unpack
from release_catalog import Catalog, SUITE, ROLE_SERVICE, catalog_source, load_catalog, freeze_images
from code_update import CodeUpdates
from agent_group import AGENT_NAME, RELAY_NAME, AgentGroup
from update_feedback import MESSAGES, failure_code, failure_for

PANSOU_IMAGE = "ghcr.io/fish2018/pansou-web:latest"
NAMES = {"automedia": "automedia", "pansou": "pansou-app",
         "drivemby-agent": AGENT_NAME,
         "drivemby-size-relay": RELAY_NAME,
         "update-controller": "automedia-update-controller"}


def now():
    return datetime.now(timezone.utc)


def atomic_json(path: Path, value: dict, *, mode=0o600):
    temporary = path.with_name(f".{uuid4()}.tmp")
    try:
        with temporary.open("x") as stream:
            os.chmod(temporary, mode)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


class Docker:
    def __init__(self, root: Path, log: Path):
        self.root, self.log = root, log

    def call(self, *args, capture=False, timeout=1800, max_bytes=None):
        # Never include Docker stderr in the public status: it may expose env.
        with self.log.open("ab") as output:
            if capture and max_bytes is not None:
                process = subprocess.Popen(["docker", *map(str, args)], stdout=subprocess.PIPE, stderr=output)
                result_bytes = bytearray()
                deadline = time.monotonic() + timeout
                try:
                    while True:
                        if time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(process.args, timeout)
                        if not select.select([process.stdout], [], [], .1)[0]:
                            continue
                        chunk = os.read(process.stdout.fileno(), min(65536, max_bytes + 1 - len(result_bytes)))
                        if not chunk:
                            break
                        result_bytes.extend(chunk)
                        if len(result_bytes) > max_bytes:
                            raise ValueError("docker_output_oversize")
                    code = process.wait(timeout=max(.1, deadline-time.monotonic()))
                    if code:
                        raise subprocess.CalledProcessError(code, process.args)
                    return bytes(result_bytes)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    process.stdout.close()
            result = subprocess.run(["docker", *map(str, args)], stdout=subprocess.PIPE if capture else output,
                                    stderr=output, timeout=timeout, check=True)
        return result.stdout if capture else None

    def inspect(self, name):
        return json.loads(self.call("inspect", name, capture=True))[0]

    def image(self, name):
        return json.loads(self.call("image", "inspect", name, capture=True))[0]

    def compose(self, *args, override: Path | None = None):
        from compose_file import projection
        command = ["compose", "--project-name", "automedia", "--project-directory", str(self.root),
                   "--env-file", str(self.root / ".env"), "-f", str(self.root / "docker-compose.yml")]
        expected = None
        if override:
            expected = json.loads(self.call(*command, '-f', override, 'config', '--format', 'json', capture=True, max_bytes=2*1024*1024))
        with projection(self.root, override) if override else nullcontext():
            if expected is not None:
                actual = json.loads(self.call(*command, 'config', '--format', 'json', capture=True, max_bytes=2*1024*1024))
                if actual != expected:
                    raise RuntimeError('compose_projection_semantics_changed')
            self.call(*command, *args)

    def ready(self, container, *, seconds=180):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            state = self.inspect(container)["State"]
            if state.get("Running") and state.get("Health", {}).get("Status") == "healthy":
                return
            time.sleep(2)
        raise RuntimeError("service_health_timeout")


class NasDocker(Docker):
    """Resolve fixed service names in the controller's own Compose project."""

    def __init__(self, root, log):
        super().__init__(root, log)
        container = json.loads(super().call("inspect", os.environ["HOSTNAME"], capture=True))[0]
        labels = container["Config"]["Labels"]
        self.project = labels["com.docker.compose.project"]
        if not self.project or labels["com.docker.compose.service"] != "update-controller":
            raise ValueError("nas_controller_project_invalid")

    def call(self, *args, **kwargs):
        if args[:2] == ("image", "inspect"):
            return super().call(*args, **kwargs)
        command = args[0]
        if command == "inspect":
            logical = args[1]
            service = next(service for service, name in NAMES.items() if name == logical)
        elif command in {"exec", "start", "stop", "restart"} and "automedia" in args:
            logical = service = "automedia"
        else:
            raise ValueError("nas_manages_image_updates")
        result = super().call("ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={self.project}",
                              "--filter", f"label=com.docker.compose.service={service}",
                              "--filter", "label=com.docker.compose.oneoff=False", capture=True, max_bytes=1024)
        identifier = result.decode().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identifier):
            raise ValueError("nas_service_identity_ambiguous")
        return super().call(*(identifier if arg == logical else arg for arg in args), **kwargs)


class Controller:
    def __init__(self, root: Path, work: Path, media: Path, docker=None):
        self.root, self.work, self.media = root, work, media
        if (not all(path.is_absolute() and not path.is_symlink() for path in (root, work, media))
                or root == work or root.is_relative_to(work) or work.is_relative_to(root)):
            raise ValueError("invalid_controller_paths")
        self.channel = work / "channel"
        self.private = work / "private"
        self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        image_owner = os.environ.get("AUTOMEDIA_IMAGE_OWNER", "controller")
        if image_owner not in {"controller", "nas"}:
            raise ValueError("unknown_image_owner")
        self.nas_images = image_owner == "nas"
        self.docker = docker or (NasDocker if self.nas_images else Docker)(root, self.private / "controller.log")
        self.guard = threading.RLock()
        self.state_path = self.private / "state.json"
        self.state = {"handled": [], "transaction": None}
        self.status = SystemUpdateStatus(available=True)
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            self.status = SystemUpdateStatus.model_validate(self.state["status"])
        self.status.components = [item for item in self.status.components if item.id in MANAGED_UPDATE_SERVICES]
        for item in self.status.components:
            item.automatic = self.automatic_for(item.id)
        self.stop = threading.Event()
        self.passive = threading.Event()
        self.instance_health = False
        self.suite_mode = False
        self.catalog = None
        self.catalog_error = None
        snapshot = self.state.get('catalogSnapshot')
        if snapshot:
            self.catalog_error = snapshot.get('error')
            if snapshot.get('catalog'):
                try:
                    self.catalog = Catalog.parse(json.dumps(snapshot['catalog']).encode())
                except ValueError as error:
                    if str(error) != 'catalog_image_not_allowed' or self.state.get('transaction'):
                        raise
                    # This is cached discovery from before a package cutover.
                    self.state.pop('catalogSnapshot', None)
                    self.status.checkedAt = None
                    self.status.targetVersion = None
                    for item in self.status.components:
                        if item.id in SUITE:
                            item.canUpdate = item.updateAvailable = False
                            item.latestVersion = None
        self.code = CodeUpdates(self)
        self.last_recovery = False

    @property
    def release_channel(self):
        return self.state.get('releaseChannel', 'stable')

    @property
    def suite_automatic(self):
        return self.release_channel == 'stable' and self.state.get('suiteAutomatic') is True

    def automatic_for(self, service):
        return self.suite_automatic if service in SUITE else service == 'pansou' and self.status.automatic

    def persist(self):
        if self.passive.is_set():
            return
        with self.guard:
            details = self.run_details()
            if details:
                if details.phase != self.status.run.phase:
                    details.phase = self.status.run.phase
                    details.stage = None
                    details.stageStartedAt = now()
                details.updatedAt = now()
                self.state['runDetails'] = details.model_dump(mode='json')
            history = self.state.get('requestHistory', [])
            previous_history = history
            run = self.status.run
            if run and run.phase in {'succeeded', 'failed'}:
                entry = {'run': run.model_dump(mode='json'), 'operation': details.operation if details else None}
                entry['run']['steps'] = []
                history = [item for item in history if item['run']['id'] != str(run.id)] + [entry]
                self.state['requestHistory'] = history[-100:]
            if history and (history != previous_history or not (self.channel / 'status/request-history.json').exists()):
                atomic_json(self.channel / 'status/request-history.json', self.state['requestHistory'], mode=0o644)
            self.state["status"] = self.status.model_dump(mode="json")
            atomic_json(self.state_path, self.state)
            if details:
                atomic_json(self.channel / 'status/run-details.json', details.model_dump(mode='json'), mode=0o644)
            self.heartbeat()

    def run_details(self):
        run = self.status.run
        if run is None:
            return None
        try:
            details = UpdateRunDetails.model_validate(self.state.get('runDetails'))
            if details.runId == run.id:
                return details
        except ValueError:
            pass
        return UpdateRunDetails(runId=run.id, operation=None,
                                phase=run.phase, updatedAt=now())

    def record_failure(self, error):
        with self.guard:
            details = self.run_details()
            failure = failure_for(error, self.status.run, details.stage if details else None)
            if details and details.failure is None:
                details.failure = failure
                self.state['runDetails'] = details.model_dump(mode='json')
                self.persist()
            if details and details.failure and details.failure.service == failure.service:
                return details.failure
            return failure

    def heartbeat(self):
        with self.guard:
            if self.instance_health:
                atomic_json(Path('/tmp/updater-health.json'), {'pid': os.getpid(), 'container': os.environ.get('HOSTNAME'), 'heartbeat': now().isoformat()})
            if self.passive.is_set():
                return
            envelope = UpdateEnvelope(heartbeatAt=now(), status=self.status)
            policy = UpdatePolicyMetadata(heartbeatAt=envelope.heartbeatAt, suiteAutomatic=self.suite_automatic,
                                          releaseChannel=None if os.environ.get('AUTOMEDIA_RELEASE_CATALOG') else self.release_channel)
            atomic_json(self.channel / 'status/automatic-policy.json', policy.model_dump(mode='json', exclude_none=True), mode=0o644)
            atomic_json(self.channel / "status/current.json", envelope.model_dump(mode="json"), mode=0o644)

    def phase(self, phase, message, *, stage=None):
        with self.guard:
            assert self.status.run
            details = self.run_details()
            if self.status.run.phase != phase or self.status.run.message != message or details.stage != stage:
                details.stageStartedAt = now()
            details.phase, details.stage = phase, stage
            self.state['runDetails'] = details.model_dump(mode='json')
            self.status.run.phase = phase
            self.status.run.message = message
            self.persist()

    @contextmanager
    def exclusive(self):
        with (self.root / ".release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                from compose_file import recover
                recover(self.root)
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def image_catalog(self, pull):
        catalog = self.catalog
        catalog_error = self.catalog_error
        cached_unavailable = not pull and catalog is None and bool(catalog_error)
        try:
            if cached_unavailable:
                raise ValueError('catalog_previously_unavailable')
            if pull or catalog is None:
                catalog = load_catalog(self.docker, pull=pull, channel=self.release_channel)
            # A cached catalog is usable only while its entire image set remains
            # available. Registry access still belongs to the Docker daemon.
            freeze_images(self.docker, catalog, pull=pull)
            if pull or self.catalog is None:
                self.catalog = catalog
                self.catalog_error = catalog_error = None
                self.state['catalogSnapshot'] = {'catalog': catalog.payload(), 'error': None}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            catalog = None
            self.catalog = None
            if not cached_unavailable:
                catalog_error = MESSAGES[failure_code(error, 'checking')]
            self.catalog_error = catalog_error
            self.state['catalogSnapshot'] = {'catalog': None, 'error': catalog_error}
        return catalog, catalog_error

    def refresh(self, *, pull):
        deployed = self.code.deployed()
        self.code.discover(pull, deployed=deployed)
        if self.code.target or self.nas_images:
            catalog = catalog_error = None
            self.catalog = self.catalog_error = None
            self.state.pop("catalogSnapshot", None)
        else:
            catalog, catalog_error = self.image_catalog(pull)
        active = self.code.active() if deployed else None
        components = []
        suite_matches = []
        actual_suite = {}
        actual_versions = set()
        target_version = None
        for service, name in NAMES.items():
            if service not in MANAGED_UPDATE_SERVICES or (self.nas_images and service != "automedia"):
                continue
            current = self.docker.inspect(name)
            image = current["Image"]
            metadata = self.docker.image(image)
            names = {"automedia": "AutoMedia", "pansou": "PanSou", "drivemby-agent": "Drivemby Agent", "drivemby-size-relay": "大小中继", "update-controller": "更新控制器"}
            item = UpdateComponent(id=service, name=names[service], currentVersion=image_version(metadata) or "未标注版本", source=current["Config"]["Image"][:256])
            if service in SUITE:
                item.automatic = self.suite_automatic
                actual_suite[service] = image
                if active and service == "automedia":
                    item.currentVersion = active["version"]
                actual_versions.add(item.currentVersion)
                item.reason = catalog_error
                if self.code.target:
                    self.code.component(item, active)
                    if self.nas_images:
                        item.method = "web" if self.code.target["backend"] == active["backend"] else "backend"
                    target_version = self.code.target["version"]
                elif self.nas_images:
                    item.method = "nas"
                    saved = self.state.get("codeCandidate") if deployed else None
                    target_version = saved[1]["version"] if saved and saved[0] == self.release_channel else None
                    item.latestVersion = target_version
                    item.reason = ("此版本需到飞牛更新镜像" if target_version else
                                   "请核对飞牛项目镜像与发布源后重新检查")
                elif catalog:
                    role = next(role for role, name in ROLE_SERVICE.items() if name == service)
                    item.source = catalog.images[role]
                    # Local immutable reference comparison detects partial installations.
                    try:
                        latest = self.docker.image(catalog.images[role])
                        item.latestVersion = image_version(latest) or "未标注版本"
                        if role == 'normal':
                            target_version = item.latestVersion
                        matches = latest["Id"] == image
                    except (OSError, subprocess.SubprocessError, KeyError):
                        matches = False
                        item.reason = '候选镜像未就绪，请检查更新'
                    suite_matches.append(matches)
                    item.updateAvailable = not matches
                    item.canUpdate = item.reason is None
            else:
                source = PANSOU_IMAGE
                tag = source.rsplit(':', 1)[-1]
                current_version = official_image_version(metadata, tag=tag)
                item.currentVersion = current_version or '未标注版本'
                item.source = source
                item.automatic = self.status.automatic
                try:
                    if pull:
                        self.docker.call("pull", source)
                    latest = self.docker.image(source)
                    latest_version = official_image_version(latest, tag=tag)
                    item.latestVersion = latest_version or "未标注版本"
                    item.updateAvailable = latest["Id"] != image
                    item.canUpdate = True
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    item.reason = "无法读取发布源，请检查网络及私有镜像拉取权限"
            if service in SUITE and item.canUpdate and item.latestVersion:
                candidate = self.code.target["version"] if self.code.target else item.latestVersion
                beta = catalog_source(self.release_channel).split(":")[-1].startswith("release-beta")
                if beta != ("-beta." in candidate):
                    item.reason = "套件版本与更新通道不符"
                elif item.currentVersion.startswith("v") and candidate.startswith("v"):
                    installed_base = tuple(map(int, item.currentVersion[1:].split("-")[0].split(".")))
                    candidate_base = tuple(map(int, candidate[1:].split("-")[0].split(".")))
                    if (candidate_base < installed_base or
                        (candidate_base == installed_base and "-beta." in candidate and "-beta." not in item.currentVersion)):
                        item.reason = "所选通道版本较低，请等待新版"
                item.canUpdate = item.reason is None
            components.append(item)
        suite_items = [item for item in components if item.id in SUITE]
        if any(not item.canUpdate for item in suite_items):
            for item in suite_items:
                item.canUpdate = False
                item.reason = item.reason or '自建套件未就绪，请检查更新'
        with self.guard:
            self.status.components = components
            self.status.targetVersion = target_version
            current_version = next(iter(actual_versions)) if len(actual_versions) == 1 else None
            self.status.suiteVersion = current_version if catalog and len(suite_matches) == 3 and all(suite_matches) else None
            if active:
                self.status.suiteVersion = active["version"]
            if self.status.suiteVersion is None and not self.nas_images:
                try:
                    installed = json.loads((self.private / 'installed-release.json').read_bytes())
                    Catalog.parse(json.dumps(installed['catalog']).encode())
                    if all(actual_suite[service] == installed['images'][role] for role, service in ROLE_SERVICE.items()):
                        self.status.suiteVersion = current_version
                except (OSError, ValueError, KeyError):
                    pass
            if pull:
                self.status.checkedAt = now()
                self.state['lastRegistryCheckAt'] = self.status.checkedAt.isoformat()
            self.persist()

    def wait_idle(self):
        self.phase("waiting_idle", "等待当前任务和排队作业完成")
        release = object.__new__(Release)
        release.root = self.root
        deadline = time.monotonic() + 1800
        while True:
            try:
                release.require_idle()
                return
            except ReleaseBusy:
                if time.monotonic() >= deadline:
                    raise RuntimeError("idle_timeout") from None
                time.sleep(5)

    def current_transaction(self):
        transaction = self.state.get("transaction")
        return transaction.get("component") if self.suite_mode and transaction and transaction.get("kind") in {"suite", "upstreams"} else transaction

    def save_transaction(self, transaction):
        if self.suite_mode and (self.state.get("transaction") or {}).get("kind") in {"suite", "upstreams"}:
            self.state["transaction"]["component"] = transaction
        else:
            self.state["transaction"] = transaction
        self.persist()

    def cleanup(self, batch: Path, images):
        if self.suite_mode:
            self.state["transaction"].setdefault("deferred", []).append({"batch": str(batch), "images": list(images)})
            self.save_transaction(None)
            return
        transaction = self.current_transaction()
        if transaction and transaction.get('kind') in {'automedia', 'mediaauto'} and transaction.get('verified'):
            hold = transaction.get('hold')
            if not isinstance(hold, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', hold):
                raise ValueError('verified_recovery_image_missing')
            validate_image_role(self.docker.image(hold), hold=True)
            images = set(images) - {hold}
        self.phase("cleaning", "验收通过，清理本次临时备份和不再使用的镜像")
        # Only images recorded by this operation; no global prune, no volumes.
        for image in set(images):
            try:
                containers = self.docker.call("ps", "-aq", "--filter", f"ancestor={image}", capture=True)
                if not containers.strip():
                    self.docker.call("image", "rm", image)
            except (OSError, subprocess.SubprocessError):
                pass  # References from other tags/projects remain protected.
        shutil.rmtree(batch)
        self.save_transaction(None)

    def update_pansou(self, batch, pinned=None):
        if pinned is None:
            self.phase("pulling", "下载 PanSou 官方镜像")
            self.docker.call("pull", PANSOU_IMAGE)
        else:
            self.phase("validating", "核对 PanSou 镜像")
        candidate = pinned or self.docker.image(PANSOU_IMAGE)["Id"]
        previous = self.docker.inspect(NAMES["pansou"])["Image"]
        if candidate == previous:
            return
        self.wait_idle()
        self.save_transaction({"kind": "pansou", "previous": previous, "candidate": candidate, "verified": False})
        try:
            self.phase("backing_up", "保存 PanSou 本次更新的配置和数据副本")
            self.docker.compose("stop", "pansou")
            (batch / "pansou-data").mkdir()
            self.docker.call("cp", "pansou-app:/app/data/.", batch / "pansou-data")
            # Pin the pulled ID, even if another pull moves latest concurrently.
            override = batch / "candidate.json"
            atomic_json(override, {"services": {"pansou": {"image": candidate, "pull_policy": "never"}}})
            self.phase("restarting", "启动 PanSou 并检查服务健康状态")
            self.docker.compose("up", "-d", "--no-build", "--no-deps", "--force-recreate", "--pull", "never", "pansou", override=override)
            self.docker.ready("pansou-app")
            if self.docker.inspect("pansou-app")["Image"] != candidate:
                raise RuntimeError("pansou_image_changed")
            self.current_transaction()["verified"] = True
            self.persist()
        except BaseException as error:
            self.record_failure(error)
            self.recover_transaction(batch)
            raise
        self.cleanup(batch, [previous])

    def update_automedia(self, batch, pinned):
        self.phase("validating", "核对主服务镜像")
        candidate_id, hold_id = pinned["normal"], pinned["hold"]
        if self.docker.inspect("automedia")["Image"] == candidate_id:
            return
        self.phase("validating", "校验发布包，保留当前部署配置和私有环境")
        extraction = f"automedia-update-payload-{self.status.run.id}"
        created = False
        try:
            self.docker.call("create", "--name", extraction, "--network", "none",
                             "--tmpfs", "/data:size=1m", candidate_id)
            created = True
            self.docker.call("cp", f"{extraction}:/opt/automedia/release.tar.gz", batch / "release.tar.gz")
        finally:
            if created:
                self.docker.call("rm", extraction)
        staging, backup = batch / "source", batch / "backup"
        unpack(batch / "release.tar.gz", staging)
        for name in ("docker-compose.yml", ".env"):
            shutil.copy2(self.root / name, staging / name)
        self.wait_idle()
        self.phase("backing_up", "备份并在隔离副本上检查迁移及兼容恢复")
        control = prepare(self.root, staging, backup, candidate_id, hold_id)
        self.save_transaction({"kind": "automedia", "verified": False,
                               "previous": control["base_image"], "hold": hold_id})
        def progress(stage, message):
            phase = 'updating' if stage in {'cutover_backup', 'migration', 'startup'} else 'backing_up'
            self.phase(phase, message, stage=stage)
        release = Release(backup, progress=progress)
        try:
            for attempt in range(3):
                try:
                    release.verify(self.media)
                    break
                except ReleaseBusy:
                    state = json.loads(release.state_path.read_text())
                    if attempt == 2 or state.get("switch_started") or state.get("verified"):
                        raise
                    # verify's busy checks precede all migration and source
                    # changes. It restarts the original process in its finally.
                    # Drop only this incomplete verification and try a fresh
                    # snapshot after workers drain; never rewind live data.
                    self.recover_transaction(batch)
                    shutil.rmtree(backup)
                    self.wait_idle()
                    control = prepare(self.root, staging, backup, candidate_id, hold_id)
                    self.save_transaction({"kind": "automedia", "verified": False,
                                           "previous": control["base_image"], "hold": hold_id})
                    release = Release(backup, progress=progress)
                    self.phase("backing_up", "在途作业已结束，重新验证本次更新")
            self.phase("updating", "迁移当前数据，切换正式镜像并验证就绪")
            for attempt in range(3):
                try:
                    release.switch()
                    break
                except ReleaseBusy:
                    state = json.loads(release.state_path.read_text())
                    if attempt == 2 or state.get("switch_started"):
                        raise
                    # verify restarts the old process while probing snapshots.
                    # Its scheduler may enqueue work before cutover. Drain it
                    # and retry only while no cutover side effects have begun.
                    self.wait_idle()
                    self.phase("updating", "在途作业已结束，重新核对并切换镜像")
            self.current_transaction()["verified"] = True
            self.persist()
        except BaseException as error:
            self.record_failure(error)
            self.recover_transaction(batch)
            raise
        self.cleanup(batch, [control["base_image"]])

    def recover_transaction(self, batch):
        transaction = self.current_transaction()
        if not transaction or transaction.get("verified"):
            return
        self.phase("restarting", "更新未完成，恢复服务并保留当前数据和故障现场")
        if transaction["kind"] == "code":
            self.code.recover(transaction)
            self.last_recovery = True
            return
        if transaction["kind"] == "pansou":
            previous = transaction["previous"]
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", previous):
                raise ValueError("invalid_recovery_image")
            override = batch / "recovery.json"
            atomic_json(override, {"services": {"pansou": {"image": previous, "pull_policy": "never"}}})
            self.docker.compose("up", "-d", "--no-build", "--no-deps", "--force-recreate", "--pull", "never", "pansou", override=override)
            self.docker.ready("pansou-app")
        elif transaction["kind"] == "agent":
            group = AgentGroup(self.docker, self.phase)
            group.cleanup_probe(batch)
            if transaction.get("switched"):
                group.switch(transaction["previous"], transaction["relay"], transaction["identity"], batch / "recovery.json")
        elif transaction["kind"] in {"automedia", "mediaauto"}:
            release = Release(batch / "backup")
            state = json.loads(release.state_path.read_text())
            if state.get("switch_started") or state.get("stop_started") or (state.get("backup_started") and not state.get("verified")):
                release.recover()
        self.last_recovery = True
        self.save_transaction(None)

    def recover_interrupted(self):
        transaction = self.state.get("transaction") or {}
        if self.nas_images and transaction and transaction.get("kind") != "code":
            raise RuntimeError("legacy_update_needs_original_controller")
        if transaction.get("kind") == "code" and transaction.get("verified"):
            with self.exclusive():
                self.code.resume_verified(transaction)
            return
        if (self.state.get('transaction') or {}).get('kind') == 'upstreams':
            from upstream_batch import run_upstreams
            with self.exclusive():
                run_upstreams(self)
            return
        if self.state.get("transaction") and self.state["transaction"].get("kind") == "suite":
            from suite_update import SuiteUpdate
            SuiteUpdate(self).resume_committed()
            return
        run = self.status.run
        if not run or (run.phase not in ACTIVE_UPDATE_PHASES and not self.state.get("transaction")):
            return
        batch = self.private / str(run.id)
        with self.exclusive():
            try:
                transaction = self.state.get("transaction")
                if transaction and transaction.get("verified"):
                    images = [transaction.get("previous")]
                    self.cleanup(batch, [image for image in images if image])
                    self.finish(True, "已完成中断前通过验收的更新及清理")
                else:
                    self.record_failure(RuntimeError('update_interrupted'))
                    self.recover_transaction(batch)
                    self.status.available = True
                    self.status.reason = None
                    self.finish(False, "更新执行被中断，已核对恢复；请重新检查版本，故障现场已保留")
            except Exception:
                self.status.available = False
                self.status.reason = "中断恢复尚未完成，请先检查更新控制器日志"
                self.persist()
                raise

    def finish(self, success, message):
        with self.guard:
            details = self.run_details()
            if details and success:
                details.failure = None
                self.state['runDetails'] = details.model_dump(mode='json')
            self.status.run.phase = "succeeded" if success else "failed"
            self.status.run.message = message
            self.status.run.finishedAt = now()
            identifier = str(self.status.run.id)
            self.state["handled"] = [*self.state.get("handled", []), identifier][-100:]
            self.persist()

    def begin_request(self, request):
        self.status.run = UpdateRun(id=request.id, phase="queued", services=request.services,
                                    startedAt=now(), message="更新请求已接收")
        self.state['runDetails'] = UpdateRunDetails(
            runId=request.id, operation=request.operation, phase='queued',
            stageStartedAt=now(), updatedAt=now(),
        ).model_dump(mode='json')

    def execute(self, request):
        log = self.private / "controller.log"
        if log.exists() and log.stat().st_size > 8 * 1024 * 1024:
            log.replace(self.private / "controller.previous.log")
        self.begin_request(request)
        self.persist()
        try:
            with self.exclusive():
                if request.operation == "policy":
                    if self.nas_images and not request.services:
                        raise ValueError("nas_manages_image_updates")
                    if request.automatic is None or (request.services and (
                            len(request.services) != len(SUITE) or set(request.services) != set(SUITE))):
                        raise ValueError("invalid_update_policy")
                    if request.services:
                        if request.channel is not None:
                            if os.environ.get('AUTOMEDIA_RELEASE_CATALOG'):
                                raise ValueError('release_catalog_is_pinned')
                            if request.channel != self.release_channel:
                                self.state['releaseChannel'] = request.channel
                                self.state.pop('codeCandidate', None)
                                self.state.pop('catalogSnapshot', None)
                                self.catalog = self.catalog_error = None
                                if self.status.checkedAt:
                                    self.state['lastRegistryCheckAt'] = self.status.checkedAt.isoformat()
                                self.status.checkedAt = self.status.targetVersion = None
                                for item in self.status.components:
                                    if item.id in SUITE:
                                        item.updateAvailable = item.canUpdate = False
                                        item.latestVersion = None
                                        item.reason = '请检查所选通道的更新'
                        if self.release_channel == 'beta' and request.automatic:
                            raise ValueError('beta_requires_manual_update')
                        self.state['suiteAutomatic'] = request.automatic
                    else:
                        self.status.automatic = request.automatic
                    for item in self.status.components:
                        item.automatic = self.automatic_for(item.id)
                else:
                    if request.operation == 'update' and not set(request.services) <= MANAGED_UPDATE_SERVICES:
                        raise ValueError('unavailable_update_target')
                    # Reuse a recent checked set, but always revalidate local images.
                    # Explicit checks and stale/absent snapshots still use the registry.
                    checked = self.status.checkedAt
                    reuse = (request.operation == "update" and checked is not None
                             and timedelta(0) <= now() - checked <= timedelta(minutes=15))
                    self.phase("checking", "核对已检查的更新镜像" if reuse else "检查已配置的发布源")
                    self.refresh(pull=not reuse)
                    if request.operation == "update":
                        allowed = {item.id for item in self.status.components if item.canUpdate}
                        if not request.services or len(set(request.services)) != len(request.services) or not set(request.services) <= allowed:
                            raise ValueError("unavailable_update_target")
                        selected = list(request.services)
                        if self.nas_images:
                            if selected != ["automedia"] or not self.code.target:
                                raise ValueError("nas_manages_image_updates")
                            self.code.install(selected)
                            return
                        if set(selected) & set(SUITE):
                            from suite_update import SuiteUpdate, Delegated
                            selected = [*SUITE, *[name for name in selected if name not in SUITE]]
                            self.status.run.services = selected
                            self.status.run.steps = [UpdateStep(service=name) for name in selected]
                            if self.code.target:
                                self.code.install(selected)
                                return
                            SuiteUpdate(self).delegate(selected)
                            raise Delegated()
                        pinned_official = {service: self.docker.image(PANSOU_IMAGE)['Id'] for service in selected}
                        from upstream_batch import begin_upstreams
                        begin_upstreams(self, pinned_official)
                        return
                    elif request.services or request.automatic is not None:
                        raise ValueError("invalid_check_request")
                self.finish(True, "更新完成并通过验收" if request.operation == "update" else "版本检查完成" if request.operation == "check" else "自动更新设置已保存")
        except BaseException as error:
            from suite_update import Delegated
            if isinstance(error, Delegated):
                return
            if not isinstance(error, Exception):
                raise
            self.record_failure(error)
            # The private log retains diagnostics; never leak credentials via API.
            import traceback
            with (self.private / "controller.log").open("a") as log:
                traceback.print_exc(file=log)
            if self.state.get("transaction"):
                self.status.available = False
                self.status.reason = "更新恢复尚未完成，请先检查控制器日志"
            self.state["retryAt"] = (now() + timedelta(minutes=15)).isoformat()
            self.finish(False, "本次操作未完成；服务及数据未被清理，请检查控制器日志后重试")

    def consume(self):
        # An external metadata repair can replace this very container. Keep
        # requests queued and the independent heartbeat alive until it finishes.
        with (self.root / '.compose-repair.lock').open('a') as repair:
            try:
                fcntl.flock(repair, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return self._consume()

    def _consume(self):
        request_path = self.channel / "requests/request.json"
        try:
            # The producer's hard-link publication briefly has two links.
            try:
                raw = read_channel_file(request_path.parent, request_path.name, 4096)
            except ValueError:
                time.sleep(0.05)
                raw = read_channel_file(request_path.parent, request_path.name, 4096)
            request = UpdateRequest.model_validate_json(raw)
            if request.createdAt.tzinfo is None:
                raise ValueError("invalid_request_time")
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            request_path.unlink(missing_ok=True)
            return False
        if str(request.id) not in self.state.get("handled", []):
            if not -60 <= (now() - request.createdAt).total_seconds() <= 86400:
                self.begin_request(request)
                self.finish(False, "请求时间无效或已过期，未执行。请重新提交")
            else:
                self.execute(request)
        # A concurrent producer cannot replace this file while it exists.
        request_path.unlink(missing_ok=True)
        return True

    def automatic_services(self):
        components = {item.id: item for item in self.status.components}
        selected = []
        if self.nas_images:
            app = components.get("automedia")
            return ["automedia"] if self.suite_automatic and app and app.canUpdate and app.updateAvailable else []
        if (self.suite_automatic and all(name in components and components[name].canUpdate for name in SUITE)
                and any(components[name].updateAvailable for name in SUITE)):
            selected.extend(SUITE)
        pansou = components.get('pansou')
        if self.status.automatic and pansou and pansou.canUpdate and pansou.updateAvailable:
            selected.append('pansou')
        return selected

    def daily_check(self):
        self.execute(UpdateRequest(id=uuid4(), operation="check", createdAt=now()))
        if self.passive.is_set() or not self.status.available or self.status.run.phase != "succeeded":
            return
        selected = self.automatic_services()
        if selected:
            self.execute(UpdateRequest(id=uuid4(), operation="update", services=selected, createdAt=now()))

    def serve(self, candidate=None, token=None):
        self.instance_health = True
        from suite_update import SuiteUpdate
        inherited = SuiteUpdate(self).candidate_gate(candidate, token)
        owner = inherited or (self.private / ".controller.lock").open("a")
        if inherited is None:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def beat():
            while not self.stop.wait(10):
                self.heartbeat()
        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            try:
                self.recover_interrupted()
            except Exception as exc:
                self.status.available = False
                self.status.reason = "中断恢复尚未完成，请检查更新控制器与本批恢复材料"
                self.record_failure(exc)
                self.persist()
            self.heartbeat()
            while not self.stop.is_set():
                if self.passive.is_set():
                    fcntl.flock(owner, fcntl.LOCK_UN)
                    while not self.stop.wait(5):
                        self.heartbeat()
                    break
                if not self.status.available:
                    self.stop.wait(5)
                    continue
                if self.consume():
                    continue
                with (self.root / '.compose-repair.lock').open('a') as repair:
                    try:
                        fcntl.flock(repair, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.stop.wait(2)
                        continue
                    checked = self.status.checkedAt
                    if checked is None and self.state.get('lastRegistryCheckAt'):
                        checked = datetime.fromisoformat(self.state['lastRegistryCheckAt'])
                    retry = datetime.fromisoformat(self.state.get("retryAt", "1970-01-01T00:00:00+00:00"))
                    if now() >= retry and (checked is None or now() - checked >= timedelta(hours=24)):
                        self.daily_check()
                self.stop.wait(2)
        finally:
            self.stop.set()
            thread.join(timeout=15)
            owner.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("AUTOMEDIA_INSTALL_ROOT", "/vol1/1000/Docker/automedia")))
    parser.add_argument("--work", type=Path, default=Path(os.environ.get("AUTOMEDIA_UPDATE_ROOT", "/vol1/1000/Docker/automedia-updates")))
    parser.add_argument("--media", type=Path, default=Path(os.environ.get("AUTOMEDIA_MEDIA_ROOT", "/vol1/1000/Media")))
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--executor")
    parser.add_argument("--candidate")
    parser.add_argument("--resume-failed")
    parser.add_argument("--token")
    args = parser.parse_args()
    if args.self_test:
        from release_catalog import Catalog
        from suite_update import validate_plan
        assert Catalog and validate_plan and UpdateEnvelope.model_fields["protocol"].default == 2
        print("updater protocol 2 self-test passed")
        return
    controller = Controller(args.root, args.work, args.media)
    if args.resume_failed:
        from suite_update import SuiteUpdate
        SuiteUpdate(controller, args.resume_failed).retry_failed()
    elif args.executor:
        from suite_update import SuiteUpdate
        SuiteUpdate(controller, args.executor).execute(args.token)
    else:
        controller.serve(args.candidate, args.token)


if __name__ == "__main__":
    main()

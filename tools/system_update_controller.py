"""Single-owner updater, run outside MediaAuto with exclusive Docker access.

API requests contain only an operation and fixed service IDs. Deployment paths,
registries and subprocess arguments are owned by this controller, never clients.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from app.contracts.system_updates import (
    ACTIVE_UPDATE_PHASES, SystemUpdateStatus, UpdateComponent, UpdateEnvelope,
    UpdateRequest, UpdateRun,
)
from app.update_channel import read_channel_file
from nas_release import Release, ReleaseBusy, prepare, validate_image_role
from release_bundle import unpack
from agent_group import AGENT_IMAGE, AGENT_NAME, RELAY_NAME, AgentGroup, official_layout, validate_official_image

PANSOU_IMAGE = "ghcr.io/fish2018/pansou-web:latest"
RELEASE_IMAGE = "ghcr.io/loochenx/mediaauto"
NAMES = {"mediaauto": "mediaauto", "pansou": "pansou-app",
         "drivemby-agent": "mediaauto-drivemby-agent",
         "drivemby-size-relay": "mediaauto-drivemby-size-relay"}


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

    def call(self, *args, capture=False, timeout=1800):
        # Never include Docker stderr in the public status: it may expose env.
        with self.log.open("ab") as output:
            result = subprocess.run(["docker", *map(str, args)], stdout=subprocess.PIPE if capture else output,
                                    stderr=output, timeout=timeout, check=True)
        return result.stdout if capture else None

    def inspect(self, name):
        return json.loads(self.call("inspect", name, capture=True))[0]

    def image(self, name):
        return json.loads(self.call("image", "inspect", name, capture=True))[0]

    def compose(self, *args, override: Path | None = None):
        command = ["compose", "--project-name", "mediaauto", "--project-directory", str(self.root),
                   "--env-file", str(self.root / ".env"), "-f", str(self.root / "docker-compose.yml")]
        if override:
            command += ["-f", str(override)]
        self.call(*command, *args)

    def ready(self, container, *, seconds=180):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            state = self.inspect(container)["State"]
            if state.get("Running") and state.get("Health", {}).get("Status") == "healthy":
                return
            time.sleep(2)
        raise RuntimeError("service_health_timeout")


class Controller:
    def __init__(self, root: Path, work: Path, media: Path, docker=None):
        self.root, self.work, self.media = root, work, media
        if (not all(path.is_absolute() and not path.is_symlink() for path in (root, work, media))
                or root == work or root.is_relative_to(work) or work.is_relative_to(root)):
            raise ValueError("invalid_controller_paths")
        self.channel = work / "channel"
        self.private = work / "private"
        self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.docker = docker or Docker(root, self.private / "controller.log")
        self.guard = threading.RLock()
        self.state_path = self.private / "state.json"
        self.state = {"handled": [], "transaction": None}
        self.status = SystemUpdateStatus(available=True)
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            self.status = SystemUpdateStatus.model_validate(self.state["status"])
        self.stop = threading.Event()

    def persist(self):
        with self.guard:
            self.state["status"] = self.status.model_dump(mode="json")
            atomic_json(self.state_path, self.state)
            self.heartbeat()

    def heartbeat(self):
        with self.guard:
            envelope = UpdateEnvelope(heartbeatAt=now(), status=self.status)
            atomic_json(self.channel / "status/current.json", envelope.model_dump(mode="json"), mode=0o644)

    def phase(self, phase, message):
        with self.guard:
            assert self.status.run
            self.status.run.phase = phase
            self.status.run.message = message
            self.persist()

    @contextmanager
    def exclusive(self):
        with (self.root / ".release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def refresh(self, *, pull):
        components = []
        for service, name in NAMES.items():
            current = self.docker.inspect(name)
            image = current["Image"]
            metadata = self.docker.image(image)
            revision = (metadata["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")
            item = UpdateComponent(id=service, name={"mediaauto": "MediaAuto", "pansou": "PanSou", "drivemby-agent": "Drivemby Agent", "drivemby-size-relay": "大小中继"}[service],
                                   currentVersion=(revision or image)[:160], source=current["Config"]["Image"][:256])
            if service in {"mediaauto", "pansou", "drivemby-agent"}:
                source = f"{RELEASE_IMAGE}:latest" if service == "mediaauto" else AGENT_IMAGE if service == "drivemby-agent" else PANSOU_IMAGE
                item.source = source
                item.automatic = service in {"pansou", "drivemby-agent"} and self.status.automatic
                try:
                    if pull:
                        self.docker.call("pull", source)
                    latest = self.docker.image(source)
                    item.latestVersion = ((latest["Config"].get("Labels") or {}).get("org.opencontainers.image.revision") or latest["Id"])[:160]
                    item.updateAvailable = latest["Id"] != image
                    item.canUpdate = (service == "pansou" or (service == "drivemby-agent" and official_layout(self.docker))
                                      or (service == "mediaauto" and bool(re.fullmatch(r"[a-f0-9]{40}", item.latestVersion))))
                    if not item.canUpdate:
                        item.reason = "需先完成官方 Agent 与独立网络适配迁移" if service == "drivemby-agent" else "发布镜像缺少有效版本标识"
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    item.reason = "无法读取发布源，请检查网络及私有镜像拉取权限"
            else:
                item.reason = "本地构建的适配镜像，随专项发布验证后升级"
            components.append(item)
        with self.guard:
            self.status.components = components
            if pull:
                self.status.checkedAt = now()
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
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("idle_timeout") from None
                time.sleep(5)

    def save_transaction(self, transaction):
        self.state["transaction"] = transaction
        self.persist()

    def cleanup(self, batch: Path, images):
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

    def update_pansou(self, batch):
        self.phase("pulling", "下载 PanSou 官方最新镜像")
        self.docker.call("pull", PANSOU_IMAGE)
        candidate = self.docker.image(PANSOU_IMAGE)["Id"]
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
            self.state["transaction"]["verified"] = True
            self.persist()
        except BaseException:
            self.recover_transaction(batch)
            raise
        self.cleanup(batch, [previous])

    def update_agent(self, batch):
        if not official_layout(self.docker):
            raise RuntimeError("official_agent_migration_required")
        self.phase("pulling", "下载官方 Agent 最新镜像")
        self.docker.call("pull", AGENT_IMAGE)
        candidate = self.docker.image(AGENT_IMAGE)["Id"]
        validate_official_image(self.docker.image(candidate))
        previous = self.docker.inspect(AGENT_NAME)["Image"]
        if previous == candidate:
            return
        group = AgentGroup(self.docker, self.phase)
        expected = group.identity()
        relay = self.docker.inspect(RELAY_NAME)["Image"]
        (batch / "agent-data").mkdir()
        self.docker.call("cp", AGENT_NAME + ":/data/.", batch / "agent-data")
        self.save_transaction({"kind": "agent", "previous": previous, "relay": relay,
                               "identity": expected, "switched": False, "verified": False})
        try:
            self.phase("validating", "在隔离副本中验证官方 Agent 和现有身份")
            group.probe(candidate, batch, expected)
            self.wait_idle()
            self.state["transaction"]["switched"] = True
            self.persist()
            self.phase("restarting", "更新官方 Agent，并重建共享网络的大小中继")
            group.switch(candidate, relay, expected, batch / "candidate.json")
            self.state["transaction"]["verified"] = True
            self.persist()
        except BaseException:
            self.recover_transaction(batch)
            raise
        self.cleanup(batch, [previous])

    def update_mediaauto(self, batch):
        self.phase("pulling", "下载同一版本的正式镜像和兼容暂停镜像")
        self.docker.call("pull", f"{RELEASE_IMAGE}:latest")
        pointer = self.docker.image(f"{RELEASE_IMAGE}:latest")
        revision = (pointer["Config"].get("Labels") or {}).get("org.opencontainers.image.revision", "")
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise RuntimeError("release_revision_invalid")
        candidate, hold = f"{RELEASE_IMAGE}:sha-{revision}", f"{RELEASE_IMAGE}:hold-{revision}"
        for image, paused in ((candidate, False), (hold, True)):
            self.docker.call("pull", image)
            metadata = self.docker.image(image)
            if (metadata["Config"].get("Labels") or {}).get("org.opencontainers.image.revision") != revision:
                raise RuntimeError("release_pair_mismatch")
            validate_image_role(metadata, hold=paused)
        candidate_id, hold_id = self.docker.image(candidate)["Id"], self.docker.image(hold)["Id"]
        if candidate_id != pointer["Id"]:
            raise RuntimeError("release_pointer_changed")
        if self.docker.inspect("mediaauto")["Image"] == candidate_id:
            return
        self.phase("validating", "校验发布包，保留当前部署配置和私有环境")
        extraction = f"mediaauto-update-payload-{self.status.run.id}"
        created = False
        try:
            self.docker.call("create", "--name", extraction, "--network", "none",
                             "--tmpfs", "/data:size=1m", candidate_id)
            created = True
            self.docker.call("cp", f"{extraction}:/opt/mediaauto/release.tar.gz", batch / "release.tar.gz")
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
        self.save_transaction({"kind": "mediaauto", "verified": False,
                               "previous": control["base_image"], "hold": hold_id})
        release = Release(backup)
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
                    self.save_transaction({"kind": "mediaauto", "verified": False,
                                           "previous": control["base_image"], "hold": hold_id})
                    release = Release(backup)
                    self.phase("backing_up", "在途作业已结束，重新验证本次更新")
            self.phase("updating", "迁移当前数据，切换正式镜像并验证就绪")
            release.switch()
            self.state["transaction"]["verified"] = True
            self.persist()
        except BaseException:
            self.recover_transaction(batch)
            raise
        self.cleanup(batch, [control["base_image"], hold_id])

    def recover_transaction(self, batch):
        transaction = self.state.get("transaction")
        if not transaction or transaction.get("verified"):
            return
        self.phase("restarting", "更新未完成，恢复服务并保留当前数据和故障现场")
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
        elif transaction["kind"] == "mediaauto":
            release = Release(batch / "backup")
            state = json.loads(release.state_path.read_text())
            if state.get("switch_started") or (state.get("backup_started") and not state.get("verified")):
                release.recover()
        self.state["transaction"] = None
        self.persist()

    def recover_interrupted(self):
        run = self.status.run
        if not run or (run.phase not in ACTIVE_UPDATE_PHASES and not self.state.get("transaction")):
            return
        batch = self.private / str(run.id)
        with self.exclusive():
            try:
                transaction = self.state.get("transaction")
                if transaction and transaction.get("verified"):
                    images = [transaction.get("previous"), transaction.get("hold")]
                    self.cleanup(batch, [image for image in images if image])
                    self.finish(True, "已完成中断前通过验收的更新及清理")
                else:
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
            self.status.run.phase = "succeeded" if success else "failed"
            self.status.run.message = message
            self.status.run.finishedAt = now()
            identifier = str(self.status.run.id)
            self.state["handled"] = [*self.state.get("handled", []), identifier][-100:]
            self.persist()

    def execute(self, request):
        log = self.private / "controller.log"
        if log.exists() and log.stat().st_size > 8 * 1024 * 1024:
            log.replace(self.private / "controller.previous.log")
        self.status.run = UpdateRun(id=request.id, phase="queued", services=request.services,
                                    startedAt=now(), message="更新请求已接收")
        self.persist()
        try:
            with self.exclusive():
                if request.operation == "policy":
                    if request.automatic is None or request.services:
                        raise ValueError("invalid_update_policy")
                    self.status.automatic = request.automatic
                    for item in self.status.components:
                        item.automatic = item.id in {"pansou", "drivemby-agent"} and request.automatic
                else:
                    self.phase("checking", "检查已配置的发布源")
                    self.refresh(pull=True)
                    if request.operation == "update":
                        allowed = {item.id for item in self.status.components if item.canUpdate}
                        if not request.services or len(set(request.services)) != len(request.services) or not set(request.services) <= allowed:
                            raise ValueError("unavailable_update_target")
                        for service in request.services:
                            batch = self.private / str(request.id)
                            batch.mkdir(mode=0o700, exist_ok=False)
                            {"mediaauto": self.update_mediaauto, "pansou": self.update_pansou, "drivemby-agent": self.update_agent}[service](batch)
                            if batch.exists() and not self.state.get("transaction"):
                                shutil.rmtree(batch)
                        self.refresh(pull=False)
                    elif request.services or request.automatic is not None:
                        raise ValueError("invalid_check_request")
                self.finish(True, "更新完成并通过验收" if request.operation == "update" else "版本检查完成" if request.operation == "check" else "自动更新设置已保存")
        except Exception:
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
        request_path = self.channel / "requests/request.json"
        try:
            # The producer's hard-link publication briefly has two links.
            try:
                raw = read_channel_file(request_path.parent, request_path.name, 4096)
            except ValueError:
                time.sleep(0.05)
                raw = read_channel_file(request_path.parent, request_path.name, 4096)
            request = UpdateRequest.model_validate_json(raw)
            if request.createdAt.tzinfo is None or not -60 <= (now() - request.createdAt).total_seconds() <= 86400:
                raise ValueError("invalid_request_time")
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            request_path.unlink(missing_ok=True)
            return False
        if str(request.id) not in self.state.get("handled", []):
            self.execute(request)
        # A concurrent producer cannot replace this file while it exists.
        request_path.unlink(missing_ok=True)
        return True

    def serve(self):
        # A second owner must not overwrite this process's journal or heartbeat.
        owner = (self.private / ".controller.lock").open("a")
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.recover_interrupted()
        self.heartbeat()

        def beat():
            while not self.stop.wait(10):
                self.heartbeat()

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            while not self.stop.is_set():
                if not self.status.available:
                    self.stop.wait(5)
                    continue
                if self.consume():
                    continue
                checked = self.status.checkedAt
                retry = datetime.fromisoformat(self.state.get("retryAt", "1970-01-01T00:00:00+00:00"))
                if now() >= retry and (checked is None or now() - checked >= timedelta(hours=24)):
                    self.execute(UpdateRequest(id=uuid4(), operation="check", createdAt=now()))
                    if self.status.automatic and self.status.run.phase == "succeeded":
                        selected = [item.id for item in self.status.components if item.automatic and item.canUpdate and item.updateAvailable]
                        if selected:
                            self.execute(UpdateRequest(id=uuid4(), operation="update", services=selected, createdAt=now()))
                self.stop.wait(2)
        finally:
            self.stop.set()
            thread.join(timeout=15)
            owner.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/vol1/1000/Docker/mediaauto"))
    parser.add_argument("--work", type=Path, default=Path("/vol1/1000/Docker/mediaauto-updates"))
    parser.add_argument("--media", type=Path, default=Path("/vol1/1000/Media"))
    args = parser.parse_args()
    Controller(args.root, args.work, args.media).serve()


if __name__ == "__main__":
    main()

"""Switch a verified application release on the controller-owned read-only mount."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
from uuid import uuid4

import httpx

from app.contracts.system_updates import UpdateStep
from update_feedback import UpdateCancelled
from code_package import REVISION, extract, validate
import code_registry
from nas_release import Release
from release_catalog import Catalog, ROLE_SERVICE, catalog_source

BASE_RECORD = Path("/opt/automedia/code-release.json")
PROBE = """
import hashlib, json, urllib.request
def read(path):
    return urllib.request.urlopen('http://127.0.0.1:1158/' + path, timeout=4).read()
health = json.loads(read('readyz'))
assert health['ready']
print(json.dumps([health['codeBackend'], hashlib.sha256(read('')).hexdigest(), health['codeProcess']]))
"""


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_pointer(folder, name):
    try:
        revision = os.readlink(folder / name)
    except FileNotFoundError:
        return None
    if not REVISION.fullmatch(revision):
        raise ValueError("invalid_code_pointer")
    return revision


def point(folder, name, revision):
    link = folder / name
    if revision is None:
        link.unlink(missing_ok=True)
    else:
        if not REVISION.fullmatch(revision):
            raise ValueError("invalid_code_pointer")
        temporary = folder / (".link-" + uuid4().hex)
        temporary.symlink_to(revision)
        temporary.replace(link)
    sync_dir(folder)


class CodeUpdates:
    def __init__(self, owner):
        self.owner = owner
        self.base = None
        self.target = None
        self.layer = None
        if BASE_RECORD.exists():
            record = json.loads(BASE_RECORD.read_bytes())
            if REVISION.fullmatch(record["revision"]):
                self.base = validate(record)

    @property
    def folder(self):
        return self.owner.channel / "status/code" / self.base["revision"]

    def active(self):
        if not self.base:
            return None
        revision = read_pointer(self.folder, "current")
        if revision is None:
            return self.base
        record = validate(json.loads((self.folder / revision / "code-release.json").read_bytes()))
        if record["revision"] != revision or record["runtime"] != self.base["runtime"]:
            raise ValueError("invalid_active_code")
        return record

    def deployed(self):
        if not self.base:
            return False
        images = {}
        if self.owner.nas_images:
            cached = self.owner.state.get("nasBaseCatalog")
            try:
                if cached and cached.get("revision") == self.base["revision"]:
                    catalog = Catalog.parse(json.dumps(cached).encode())
                else:
                    catalog = code_registry.installed_catalog(self.base)
                    self.owner.state["nasBaseCatalog"] = catalog.payload()
                for role in ROLE_SERVICE:
                    image = self.owner.docker.image(catalog.images[role])
                    catalog.validate_image(role, image)
                    images[role] = image["Id"]
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
                    EOFError, tarfile.TarError):
                return False
        else:
            try:
                installed = json.loads((self.owner.private / "installed-release.json").read_bytes())
                revision = Catalog.parse(json.dumps(installed["catalog"]).encode()).revision
                if revision != self.base["revision"]:
                    return False
                images = installed["images"]
            except (OSError, ValueError, KeyError, TypeError):
                return False
        for role, service in ROLE_SERVICE.items():
            name = "automedia" if role == "normal" else "automedia-" + service
            container = self.owner.docker.inspect(name)
            if container["Image"] != images.get(role):
                return False
            if role == "normal":
                if container["Config"].get("Cmd") != ["python", "/opt/automedia/start.py"]:
                    return False
                if not any(m["Destination"] == "/run/automedia-updates/status" and not m["RW"]
                           and m["Source"] == str(self.owner.channel / "status") for m in container["Mounts"]):
                    return False
        return True

    def discover(self, pull, *, deployed, strict=False):
        self.target = self.layer = None
        if not deployed or os.environ.get("AUTOMEDIA_RELEASE_CATALOG"):
            return
        channel = self.owner.release_channel
        if pull:
            try:
                record, layer = code_registry.discover(channel)
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, EOFError, tarfile.TarError) as error:
                if strict:
                    raise RuntimeError("update_source_unavailable") from error
                self.owner.state.pop("codeCandidate", None)
                return  # Older catalogs and installations retain the image path.
            self.owner.state["codeCandidate"] = [channel, record, layer]
        saved = self.owner.state.get("codeCandidate")
        if saved and saved[0] == channel:
            record = validate(saved[1])
            if record["runtime"] == self.base["runtime"]:
                self.target, self.layer = record, saved[2]

    def component(self, item, active):
        release = self.target
        if item.id == "automedia":
            item.currentVersion = active["version"]
            item.latestVersion = release["version"]
            item.updateAvailable = release["revision"] != active["revision"]
        else:
            item.latestVersion = item.currentVersion
        item.source = catalog_source(self.owner.release_channel)
        item.canUpdate = True

    def stage(self):
        target = self.target
        self.folder.mkdir(parents=True, exist_ok=True)
        dest = self.folder / target["revision"]
        # Re-verify from the pinned registry blob on retry. Never reuse a
        # partially written directory as a new release.
        if dest.is_symlink() or dest == (self.folder / "current").resolve():
            raise ValueError("code_already_active")
        with tempfile.TemporaryDirectory(dir=self.folder, prefix=".stage-") as tmp:
            tmp = Path(tmp)
            payload = tmp / "app-code.zip"
            code_registry.download(self.layer, payload)
            tree = tmp / "tree"
            tree.mkdir()
            extract(payload, tree, target)
            if dest.exists():
                from filecmp import cmp
                files = {p.relative_to(tree) for p in tree.rglob("*") if p.is_file()}
                if files != {p.relative_to(dest) for p in dest.rglob("*") if p.is_file()} or not all(
                    cmp(tree / p, dest / p, shallow=False) for p in files
                ):
                    raise ValueError("code_release_changed")
            else:
                # Order data, directory entries, then the durable switch journal.
                for path in tree.rglob("*"):
                    if path.is_dir():
                        sync_dir(path)
                    else:
                        with path.open("rb") as stream:
                            os.fsync(stream.fileno())
                sync_dir(tree)
                tree.rename(dest)
                sync_dir(self.folder)

    def probe(self):
        result = self.owner.docker.call("exec", "automedia", "python", "-c", PROBE,
                                      timeout=12, capture=True, max_bytes=2048)
        return json.loads(result)

    def stop(self):
        self.owner.docker.call("stop", "--time", "60", "automedia")

    def start(self):
        self.owner.docker.call("start", "automedia")

    def require_idle(self):
        release = object.__new__(Release)
        release.root = self.owner.root
        release.require_idle()

    def restart(self):
        self.owner.docker.call("restart", "--time", "60", "automedia")

    def verify(self, record, *, restarted, probe=None):
        probe = probe or self.probe
        deadline = time.monotonic() + 120
        while True:
            try:
                backend, index, process = probe()
                if (backend == record["backend"] and index == record["index"]
                        and isinstance(process, str) and REVISION.fullmatch(process)
                        and (not restarted or process == record["revision"])):
                    return process
            except (subprocess.SubprocessError, ValueError, OSError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("code_release_health_failed")
            time.sleep(1)

    def verify_recovery(self, record, *, restarted):
        return self.verify(record, restarted=restarted)

    def app_step(self):
        steps = self.owner.status.run.steps
        for step in steps:
            if step.service == "automedia":
                return step
        step = UpdateStep(service="automedia")
        steps.append(step)
        return step

    def recovered(self, record):
        step = self.app_step()
        step.state, step.message = "recovered", f"已恢复到 {record['version']}，已通过就绪检查。"

    def recover(self, transaction):
        try:
            if not self.deployed() or transaction["base"] != self.base["revision"]:
                raise RuntimeError("code_recovery_base_changed")
            self.owner.phase("recovering", "恢复上一个应用版本")
            point(self.folder, "current", transaction["previous"])
            # Journals from v4.0.40 only recorded the old current pointer.
            point(self.folder, "previous", transaction.get("previousAssets"))
            if transaction["restart"]:
                self.restart()
            active = self.active()
            self.verify_recovery(active, restarted=transaction["restart"])
        except Exception:
            step = self.app_step()
            step.state, step.message = "failed", "恢复未完成，当前版本待核实。"
            raise
        self.recovered(active)
        self.owner.save_transaction(None)

    def resume_verified(self, transaction):
        if not self.deployed() or transaction["base"] != self.base["revision"]:
            raise RuntimeError("code_recovery_base_changed")
        if read_pointer(self.folder, "current") != transaction["target"]:
            raise RuntimeError("code_recovery_target_changed")
        transaction["process"] = self.verify(self.active(), restarted=transaction["restart"])
        self.complete(transaction)

    def complete(self, transaction):
        owner = self.owner
        keep = {transaction["target"], transaction["previous"], transaction["process"]}
        for path in self.folder.iterdir():
            if path.is_dir() and REVISION.fullmatch(path.name) and path.name not in keep:
                shutil.rmtree(path)
        owner.status.available = True
        owner.status.reason = None
        if transaction["official"]:
            from upstream_batch import begin_upstreams
            begin_upstreams(owner, transaction["official"], preserve_steps=True)
        else:
            owner.refresh(pull=False)
            # Publish the terminal result and clear the journal in the same persist.
            owner.state["transaction"] = None
            owner.finish(True, "应用代码更新完成并通过验收")

    def install(self, selected):
        owner = self.owner
        before, target = self.active(), self.target
        owner.status.run.targetVersion = target["version"]
        owner.status.run.steps = [UpdateStep(service=s, state="skipped" if s in
            ("update-controller", "drivemby-size-relay") else "pending") for s in selected]
        official = {"pansou": owner.docker.image("ghcr.io/fish2018/pansou-web:latest")["Id"]} if "pansou" in selected else {}
        if before["revision"] != target["revision"]:
            step = self.app_step()
            step.state = "running"
            restart = before["backend"] != target["backend"]
            try:
                owner.phase("pulling", "下载并校验应用代码包")
                self.stage()
                if restart:
                    owner.wait_idle()
            except UpdateCancelled:
                step.state, step.message = "skipped", "已取消，应用版本未切换。"
                raise
            except Exception as error:
                owner.record_failure(error)
                step.state, step.message = "failed", "应用版本尚未切换。"
                raise
            transaction = dict(kind="code", base=self.base["revision"], restart=restart, target=target["revision"],
                               previous=read_pointer(self.folder, "current"),
                               previousAssets=read_pointer(self.folder, "previous"))
            owner.save_transaction(transaction)
            try:
                owner.phase("updating", "切换应用代码" if restart else "切换网页资源")
                if restart:
                    self.stop()
                    self.require_idle()
                point(self.folder, "previous", transaction["previous"])
                point(self.folder, "current", target["revision"])
                if restart:
                    self.start()
                owner.phase("validating", "检查网页和主服务就绪状态")
                process = self.verify(target, restarted=restart)
            except Exception as error:
                owner.record_failure(error)
                self.recover(transaction)
                raise
            step.state = "succeeded"
            transaction.update(verified=True, process=process, official=official)
            owner.save_transaction(transaction)
            self.complete(transaction)
        elif official:
            from upstream_batch import begin_upstreams
            self.app_step().state = "skipped"
            begin_upstreams(owner, official, preserve_steps=True)
        else:
            self.app_step().state = "skipped"
            owner.finish(True, "应用已是最新版本")

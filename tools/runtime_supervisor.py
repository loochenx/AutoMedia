"""Own one application child and the existing update journal inside the NAS main image."""
# ruff: noqa: E402
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

# Isolated Python starts without the working directory. Import only baked code.
sys.path[:0] = [str(Path(__file__).resolve().parent), "/app"]
import code_registry
from app.contracts.system_updates import ACTIVE_UPDATE_PHASES, UpdateBlockers, UpdateComponent, UpdateDrain, UpdateIdleReport
from app.update_channel import cancel_path, cutover_lock
from code_update import BASE_RECORD, REVISION, CodeUpdates, on_release_channel, point, read_pointer, release_version
from nas_release import Release, ReleaseBusy
from release_catalog import REPOSITORY, catalog_source, release_repository
from update_owner import UpdateOwner, now
from update_feedback import UpdateCancelled

STORE = Path("/opt/automedia/private/store")
LAUNCHER = "/opt/automedia/start.py"
CHILD = dict(user=1000, group=1001, extra_groups=[], cwd="/app", start_new_session=True)


class ProcessCode(CodeUpdates):
    def deployed(self):
        return self.base is not None and not os.environ.get("AUTOMEDIA_CODE_DISABLED")

    def require_idle(self):
        result = subprocess.run([sys.executable, "-I", __file__, "--idle"], stdout=subprocess.PIPE, **CHILD)
        if result.returncode == 75:
            report = UpdateIdleReport.model_validate_json(result.stdout)
            raise ReleaseBusy("application_busy", tasks=report.tasks, jobs=report.jobs,
                              task_ids=report.blockers.taskIds, job_ids=report.blockers.jobIds)
        result.check_returncode()

    def start(self):
        if self.owner.child and self.owner.child.poll() is None:
            raise RuntimeError("application_already_running")
        self.owner.child = subprocess.Popen([sys.executable, "-I", LAUNCHER], **CHILD)

    def stop(self):
        child = self.owner.child
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()

    def restart(self):
        self.stop()
        self.start()

    def verify_recovery(self, record, *, restarted):
        return self.verify(record, restarted=restarted, probe=lambda: self.probe(local=True))

    def probe(self, *, local=False):
        if self.owner.child.poll() is not None:
            raise RuntimeError("application_exited")
        def read(path, limit):
            with closing(HTTPConnection("127.0.0.1", 1158, timeout=4)) as connection:
                connection.request("GET", path)
                response = connection.getresponse()
                body = response.read(limit + 1)
                if response.status != 200 or len(body) > limit:
                    raise ValueError("application_not_ready")
                return body
        try:
            health = json.loads(read("/readyz?local=true" if local else "/readyz", 65536))
            if not health.get("ready"):
                raise ValueError("application_not_ready")
            return health.get("codeBackend"), hashlib.sha256(read("/", 4 << 20)).hexdigest(), health.get("codeProcess")
        except HTTPException as error:
            raise ValueError("application_not_ready") from error


class Supervisor(UpdateOwner):
    supports_cancel = True
    supports_install_context = True
    root = Path("/")
    exclusive = staticmethod(nullcontext)

    def __init__(self, work):
        super().__init__(work)
        self.child = None
        self.code = ProcessCode(self)
        self.drain = self.channel / "status/draining"

    def save_transaction(self, transaction):
        self.state["transaction"] = transaction
        self.persist()

    def wait_idle(self):
        self.drain_counts = self.blockers = None
        self.drain.touch()
        self.phase("waiting_idle", "等待当前任务和排队作业完成")
        deadline = time.monotonic() + 1800
        requests = self.channel / "requests"
        marker = cancel_path(requests, self.status.run.id)
        while True:
            if marker.exists():
                raise UpdateCancelled()
            try:
                self.code.require_idle()
            except ReleaseBusy as busy:
                with self.guard:
                    counts = UpdateDrain(tasks=busy.tasks, jobs=busy.jobs)
                    blockers = UpdateBlockers(taskIds=busy.task_ids, jobIds=busy.job_ids)
                    if (counts, blockers) != (self.drain_counts, self.blockers):
                        self.drain_counts, self.blockers = counts, blockers
                        self.heartbeat()
                if time.monotonic() >= deadline:
                    raise RuntimeError("idle_timeout") from None
                time.sleep(2)
                continue
            with cutover_lock(requests):
                if marker.exists():
                    raise UpdateCancelled()
                self.phase("updating", "切换应用代码")
                return

    def execute(self, request):
        try:
            super().execute(request)
        finally:
            if request.operation == "update":
                cancel_path(self.channel / "requests", request.id).unlink(missing_ok=True)
                if not self.state.get("transaction"):
                    self.drain.unlink(missing_ok=True)

    def refresh(self, *, pull):
        active = self.code.active()
        try:
            self.code.discover(pull, deployed=self.code.deployed(), strict=True)
        except RuntimeError:
            self.state["registryRetryAt"] = (now() + timedelta(minutes=5)).isoformat()
            raise
        if pull:
            self.state.pop("registryRetryAt", None)
        item = UpdateComponent(id="automedia", name="AutoMedia", source=catalog_source(self.release_channel),
                               currentVersion=active["version"], automatic=self.suite_automatic, method="nas")
        saved = self.state.get("codeCandidate")
        if self.code.target:
            target = self.code.target
            self.code.component(item, active)
            item.method = "web" if target["backend"] == active["backend"] else "backend"
            if not on_release_channel(target, self.release_channel) or release_version(target) < release_version(active):
                item.canUpdate = False
                item.reason = "所选通道版本较低或不匹配，请重新检查"
        elif saved and saved[0] == self.release_channel:
            latest = saved[1]
            if on_release_channel(latest, self.release_channel) and release_version(latest) >= release_version(active):
                item.latestVersion = latest["version"]
                item.reason = "此版本需到飞牛更新镜像"
        with self.guard:
            self.plan_token = None
            if item.updateAvailable and item.canUpdate:
                identity = [self.release_channel, active["revision"], item.method, self.code.target]
                self.plan_token = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            self.status.components = [item]
            self.status.suiteVersion = active["version"]
            self.status.targetVersion = item.latestVersion
            if pull:
                self.status.checkedAt = now()
            self.persist()

    def automatic_services(self):
        return [item.id for item in self.status.components if item.automatic and item.canUpdate and item.updateAvailable]

    def boot(self):
        journal = self.state.get("transaction")
        code = self.code
        if not code.base:
            raise RuntimeError("image_release_identity_missing")
        if self.state.get("runtimeBase") and not Path("/data/automedia.sqlite").is_file():
            raise RuntimeError("previous_database_mount_missing")
        if not code.deployed():
            subprocess.run([sys.executable, "-I", __file__, "--migrate"], check=True, **CHILD)
            code.start()
            self.status.available = False
            self.status.reason = "恢复模式已暂停后台任务与应用更新"
            self.persist()
            return
        if journal:
            previous_base = journal.get("base", "")
            if (journal.get("kind") != "code" or not REVISION.fullmatch(previous_base)
                    or journal.get("official") or not self.status.run):
                raise RuntimeError("finish_previous_release_before_handover")
            folder = code.folder.parent / previous_base
            if journal.get("verified"):
                if read_pointer(folder, "current") != journal["target"]:
                    raise RuntimeError("code_recovery_target_changed")
            else:
                point(folder, "current", journal["previous"])
                point(folder, "previous", journal.get("previousAssets"))
        base_changed = self.state.get("runtimeBase") != code.base["revision"]
        if base_changed:
            subprocess.run([sys.executable, "-I", __file__, "--migrate"], check=True, **CHILD)
        repository = release_repository()
        if base_changed or self.state.get("runtimeRepository", REPOSITORY) != repository:
            self.state.pop("codeCandidate", None)
            self.state.pop("registryRetryAt", None)
            self.status.checkedAt = None
        self.state.update(runtimeBase=code.base["revision"], runtimeRepository=repository)
        code.start()
        active = code.active()
        process = code.verify_recovery(active, restarted=True)
        self.status.available, self.status.reason = True, None
        if journal and journal.get("verified"):
            if journal["base"] == code.base["revision"]:
                journal["process"] = process
                code.complete(journal)
            else:
                self.state["transaction"] = None
                self.finish(True, "上一版应用更新已验收，镜像交接完成")
        elif journal or (self.status.run and self.status.run.phase in ACTIVE_UPDATE_PHASES):
            self.record_failure(RuntimeError("update_interrupted"))
            if journal or any(step.service == "automedia" and step.state == "running" for step in self.status.run.steps):
                if journal and journal["base"] == code.base["revision"]:
                    code.recovered(active)
                else:
                    step = code.app_step()
                    step.state, step.message = "failed", f"当前运行 {active['version']}，已通过就绪检查。"
            self.state["transaction"] = None
            self.finish(False, "上一次更新已中断，已核对当前应用版本")
        if self.status.run:
            cancel_path(self.channel / "requests", self.status.run.id).unlink(missing_ok=True)
        self.drain.unlink(missing_ok=True)
        self.refresh(pull=False)

    def should_check(self, current):
        registry_retry = self.state.get("registryRetryAt")
        if registry_retry:
            return current >= datetime.fromisoformat(registry_retry)
        checked = self.status.checkedAt
        retry = datetime.fromisoformat(self.state.get("retryAt", "1970-01-01T00:00:00+00:00"))
        return current >= retry and (checked is None or current - checked >= timedelta(days=1))

    def serve(self):
        try:
            self.boot()
            def beat():
                while not self.stop.wait(10):
                    self.heartbeat()
            threading.Thread(target=beat, daemon=True).start()
            while self.child.poll() is None:
                if self.status.available and not self._consume() and self.should_check(now()):
                    self.daily_check()
                time.sleep(1)
            raise RuntimeError("application_exited")
        finally:
            self.stop.set()
            self.code.stop()


def main():
    if sys.argv[1:] == ["--idle"] and os.getuid() == 1000:
        release = object.__new__(Release)
        release.root = Path("/")
        try:
            release.require_idle(preserve_paused_transfers=True)
        except ReleaseBusy as busy:
            report = UpdateIdleReport(tasks=busy.tasks, jobs=busy.jobs,
                                    blockers=UpdateBlockers(taskIds=busy.task_ids, jobIds=busy.job_ids))
            print(report.model_dump_json())
            sys.exit(75)
        return
    if len(sys.argv) == 2 and sys.argv[1] in {"--migrate", "--migration-preflight", "--migration-receipt"} and os.getuid() == 1000:
        from nas_migration import migrate, preflight, read_receipt

        data = Path("/data")
        if sys.argv[1] == "--migration-receipt":
            report = read_receipt(data)
            if report is None:
                sys.exit("未找到镜像迁移回执")
            print(report.model_dump_json())
            return
        record = json.loads(BASE_RECORD.read_bytes())
        if sys.argv[1] == "--migration-preflight":
            if not os.statvfs(data).f_flag & os.ST_RDONLY:
                sys.exit("镜像预检需要只读挂载 /data")
            report = preflight(data, record["revision"], record["version"])
        else:
            report = migrate(data, record["revision"], record["version"])
        print(report.model_dump_json(), flush=True)
        if report.state not in {"ready", "succeeded"}:
            sys.exit(75 if report.state == "blocked" else 1)
        return
    if os.getuid() != 0 or sys.argv[1:]:
        raise RuntimeError("invalid_supervisor_invocation")
    os.umask(0o022)
    public = Path("/run/automedia-updates")
    for name in ("status", "requests"):
        if not (public / name).samefile(STORE / "channel" / name):
            raise RuntimeError("update_channel_mount_mismatch")
    if not all(os.statvfs(path).f_flag & os.ST_RDONLY for path in ("/app", public / "status", STORE / "registry")):
        raise RuntimeError("update_mount_must_be_read_only")
    private = STORE / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    with (private / ".controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code_registry.CONFIG = STORE / "registry/config.json"
        owner = Supervisor(STORE)
        def shutdown(signum, frame):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        owner.serve()


if __name__ == "__main__":
    main()

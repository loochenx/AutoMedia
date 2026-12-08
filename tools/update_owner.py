"""Durable update requests, status and history shared across the NAS handover."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from app.contracts.system_updates import (
    MANAGED_UPDATE_SERVICES, SUITE_UPDATE_SERVICES as SUITE, SystemUpdateStatus, UpdateEnvelope,
    UpdateInstallContext, UpdatePolicyMetadata, UpdateRequest, UpdateRun, UpdateRunDetails,
)
from app.update_channel import read_channel_file
from update_feedback import UpdateCancelled, failure_for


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


class UpdateOwner:
    supports_cancel = False
    drain_counts = None
    supports_install_context = False
    blockers = None
    plan_token = None

    def __init__(self, work):
        self.work = work
        self.channel = work / "channel"
        self.private = work / "private"
        self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self._published_history = None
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

    @property
    def release_channel(self):
        return self.state.get('releaseChannel', 'stable')

    @property
    def suite_automatic(self):
        return self.release_channel == 'stable' and self.state.get('suiteAutomatic') is True

    def automatic_for(self, service):
        return self.suite_automatic if service in SUITE else service == 'pansou' and self.status.automatic

    def persist(self):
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
            run = self.status.run
            if run and run.phase in {'succeeded', 'failed'}:
                entry = {'run': run.model_dump(mode='json'), 'operation': details.operation if details else None}
                for step in entry['run']['steps']:
                    if step['state'] not in {'recovered', 'failed'}:
                        step['message'] = ''
                if details and details.failure:
                    entry['failure'] = details.failure.model_dump(mode='json', exclude={'message'})
                history = [item for item in history if item['run']['id'] != str(run.id)] + [entry]
                self.state['requestHistory'] = history[-100:]
            self.state["status"] = self.status.model_dump(mode="json")
            atomic_json(self.state_path, self.state)
            # A terminal receipt is public only after its owner has committed it.
            # Republish it on startup even when a previous projection still exists.
            history = self.state.get("requestHistory")
            path = self.channel / "status/request-history.json"
            if history is not None and (history != self._published_history or not path.exists()):
                atomic_json(path, history, mode=0o644)
                self._published_history = history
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
            envelope = UpdateEnvelope(heartbeatAt=now(), status=self.status)
            waiting = self.supports_cancel and self.status.run and self.status.run.phase == "waiting_idle"
            policy = UpdatePolicyMetadata(heartbeatAt=envelope.heartbeatAt, suiteAutomatic=self.suite_automatic,
                                          canCancel=True if waiting else None, drain=self.drain_counts if waiting else None,
                                          releaseChannel=None if os.environ.get('AUTOMEDIA_RELEASE_CATALOG') else self.release_channel)
            if self.supports_install_context:
                context = UpdateInstallContext(heartbeatAt=envelope.heartbeatAt, planToken=self.plan_token,
                                               blockers=self.blockers if waiting else None)
                atomic_json(self.channel / "status/install-context.json", context.model_dump(mode="json"), mode=0o644)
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
                    if not request.services:
                        raise ValueError("nas_manages_image_updates")
                    if request.automatic is None or (request.services and (
                            len(request.services) != len(SUITE) or set(request.services) != set(SUITE))):
                        raise ValueError("invalid_update_policy")
                    if request.services:
                        if request.channel is not None:
                            if os.environ.get('AUTOMEDIA_RELEASE_CATALOG'):
                                raise ValueError('release_catalog_is_pinned')
                            if request.channel != self.release_channel:
                                self.plan_token = None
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
                    reuse = (request.operation == "update" and not request.checkFirst
                             and checked is not None and not self.state.get("registryRetryAt")
                             and timedelta(0) <= now() - checked <= timedelta(minutes=15))
                    self.phase("checking", "核对待安装版本" if reuse else "检查已配置的发布源")
                    self.refresh(pull=not reuse)
                    if request.operation == "update":
                        if request.checkFirst:
                            app = next((item for item in self.status.components if item.id == "automedia"), None)
                            if app is None or app.method not in ("web", "backend") or not (app.canUpdate and app.updateAvailable):
                                self.status.run.services = []
                                self.finish(True, "当前已是最新版" if app and app.canUpdate else "没有可安装的应用更新")
                                return
                        if request.planToken is not None and request.planToken != self.plan_token:
                            raise ValueError("install_plan_changed")
                        allowed = {item.id for item in self.status.components if item.canUpdate}
                        if not request.services or len(set(request.services)) != len(request.services) or not set(request.services) <= allowed:
                            raise ValueError("unavailable_update_target")
                        self.apply(list(request.services))
                        return
                    elif request.services or request.automatic is not None:
                        raise ValueError("invalid_check_request")
                self.finish(True, "更新完成并通过验收" if request.operation == "update" else "版本检查完成" if request.operation == "check" else "自动更新设置已保存")
        except UpdateCancelled:
            self.finish(False, "更新已取消")
        except Exception as error:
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

    def daily_check(self):
        self.execute(UpdateRequest(id=uuid4(), operation="check", createdAt=now()))
        if not self.status.available or self.status.run.phase != "succeeded":
            return
        selected = self.automatic_services()
        if selected:
            self.execute(UpdateRequest(id=uuid4(), operation="update", services=selected, createdAt=now()))

    def apply(self, selected):
        if selected != ["automedia"] or not self.code.target:
            raise ValueError("nas_manages_image_updates")
        self.code.install()

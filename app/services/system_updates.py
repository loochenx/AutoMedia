"""An unprivileged API bridge: no Docker access, shell commands or network I/O."""

import json
import os
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from app.config import AppPaths
from app.version import version_label
from app.contracts.diagnostics import DiagnosticEntry, DiagnosticReport
from app.contracts.system_updates import (
    ACTIVE_UPDATE_PHASES, INSTALL_PLAN_CHANGED, MANAGED_UPDATE_SERVICES, SUITE_UPDATE_SERVICES, NasMigrationReport, SystemUpdateView, UpdateAccepted, UpdateEnvelope,
    UpdateInstallContext, UpdateOperation, UpdatePolicyMetadata, UpdateRequest, UpdateRequestReceipt, UpdateRun, UpdateRunDetails, UpdateServiceID,
)
from app.security import redact_sensitive
from app.update_channel import NAS_MIGRATION_RECEIPT, cancel_path, cutover_lock, read_channel_file


class UpdateUnavailable(ValueError):
    pass


class UpdateConflict(ValueError):
    pass


class UpdatePlanChanged(UpdateConflict):
    pass


class SystemUpdates:
    MAX_STATUS_BYTES = 64 * 1024
    IMAGE_RELEASE = Path("/opt/automedia/code-release.json")

    def __init__(self, channel: Path):
        self.channel = channel

    def status(self, *, now: datetime | None = None) -> SystemUpdateView:
        status = self._status(now=now)
        # Immutable metadata packaged in the native image, never the mutable
        # active-release directory, registry target or last migration receipt.
        try:
            with self.IMAGE_RELEASE.open("rb") as stream:
                raw = stream.read(8193)
            if len(raw) <= 8192:
                record = json.loads(raw)
                version = version_label(record.get("version")) if isinstance(record, dict) and record.get("schema") == 1 else None
                if version:
                    status.nativeImageVersion = version
        except (OSError, ValueError, UnicodeError):
            pass
        try:
            status.nasMigration = NasMigrationReport.model_validate_json(
                read_channel_file(AppPaths.ROOT, NAS_MIGRATION_RECEIPT, self.MAX_STATUS_BYTES)
            )
        except (OSError, ValueError):
            pass
        return status

    def _status(self, *, now: datetime | None = None) -> SystemUpdateView:
        try:
            if not self.channel.is_absolute() or self.channel.is_symlink():
                raise ValueError("invalid_update_channel")
            directory = self.channel / "status"
            for attempt in range(13):
                envelope = UpdateEnvelope.model_validate_json(read_channel_file(directory, "current.json", self.MAX_STATUS_BYTES))
                try:
                    policy = UpdatePolicyMetadata.model_validate_json(read_channel_file(directory, "automatic-policy.json", 4096))
                except (OSError, ValueError):
                    policy = None
                try:
                    context = UpdateInstallContext.model_validate_json(read_channel_file(directory, "install-context.json", 4096))
                except (OSError, ValueError):
                    context = None
                # Sidecars precede the matching envelope. A rollback can leave an older sidecar behind.
                if attempt == 12 or not any(item and item.heartbeatAt > envelope.heartbeatAt for item in (policy, context)):
                    break
                time.sleep(.005)
            if envelope.heartbeatAt.tzinfo is None:
                raise ValueError("update_heartbeat_missing_timezone")
            age = ((now or datetime.now(timezone.utc)) - envelope.heartbeatAt).total_seconds()
            status = SystemUpdateView.model_validate(envelope.status.model_dump(exclude_unset=True))
            if context and context.heartbeatAt > envelope.heartbeatAt:
                # A new preview is being published. Do not present an unbound install action.
                status.planToken = None
            if envelope.protocol == 2 and context and context.heartbeatAt == envelope.heartbeatAt:
                status.planToken = context.planToken
                if status.run and status.run.phase == "waiting_idle":
                    status.blockers = context.blockers
            if envelope.protocol == 2 and policy and policy.heartbeatAt == envelope.heartbeatAt:
                status.suiteAutomatic = policy.suiteAutomatic
                if policy.canCancel is not None:
                    status.canCancel = policy.canCancel
                if policy.drain is not None:
                    status.drain = policy.drain
            status.components = [component for component in status.components if component.id in MANAGED_UPDATE_SERVICES]
            for component in status.components:
                if component.id == "automedia":
                    # Upgrade the display name even when the controller still writes the old name.
                    component.name = "AutoMedia"
                    if envelope.protocol == 1:
                        component.canUpdate = False
                        component.reason = "自建套件更新需要初始化新版执行器"
                if component.reason:
                    component.reason = redact_sensitive(component.reason)
            status.heartbeatAt = envelope.heartbeatAt
            status.connected = -10 <= age <= 60
            if not status.connected:
                status.available = False
                status.reason = "更新执行器已离线"
            if status.run:
                status.run.message = redact_sensitive(status.run.message)
            if status.reason:
                status.reason = redact_sensitive(status.reason)
            if status.available and not (status.run and status.run.phase in ACTIVE_UPDATE_PHASES):
                try:
                    pending = UpdateRequest.model_validate_json(
                        read_channel_file(self.channel / "requests", "request.json", 4096)
                    )
                    if status.run is None or status.run.id != pending.id:
                        status.run = UpdateRun(
                            id=pending.id, phase="queued", services=pending.services,
                            startedAt=pending.createdAt, message="更新请求已排队",
                        )
                        status.runDetails = UpdateRunDetails(
                            runId=pending.id, operation=pending.operation, phase="queued",
                            updatedAt=pending.createdAt,
                        )
                except FileNotFoundError:
                    pass
            if status.run:
                for step in status.run.steps:
                    step.message = redact_sensitive(step.message)
                try:
                    details = UpdateRunDetails.model_validate_json(
                        read_channel_file(self.channel / "status", "run-details.json", 8192)
                    )
                    if (details.runId == status.run.id and
                            status.run.startedAt - timedelta(seconds=10) <= details.updatedAt <= envelope.heartbeatAt + timedelta(seconds=10)):
                        if details.failure:
                            details.failure.message = redact_sensitive(details.failure.message)
                        if details.phase != status.run.phase:
                            details = details.model_copy(update={"stage": None, "stageStartedAt": None})
                        status.runDetails = details
                except (OSError, ValueError):
                    pass
            return status
        except (OSError, ValueError):
            return SystemUpdateView(available=False, connected=False, reason="更新执行器未连接或状态不可用")

    def cancel(self, request_id: UUID) -> UpdateAccepted:
        requests = self.channel / "requests"
        with cutover_lock(requests) as directory:
            status = self.status()
            if not status.available or not status.connected:
                raise UpdateUnavailable("更新执行器暂不可用")
            if status.run and status.run.id == request_id and status.run.phase == "failed" and status.run.message == "更新已取消":
                return UpdateAccepted(requestId=request_id)
            if not (status.canCancel and status.run and status.run.id == request_id and status.run.phase == "waiting_idle"):
                raise UpdateConflict("当前更新无法取消")
            name = cancel_path(requests, request_id).name
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            except FileExistsError:
                return UpdateAccepted(requestId=request_id)
            os.close(fd)
            os.fsync(directory)
            return UpdateAccepted(requestId=request_id)

    def _recorded_run(self, request_id: UUID):
        status = self.status()
        run, operation, failure = None, None, {}
        if status.run and status.run.id == request_id:
            run = status.run
            if status.runDetails:
                operation = status.runDetails.operation
                if status.runDetails.failure:
                    failure = status.runDetails.failure.model_dump(exclude={"message"})
        if run is None or run.phase in ACTIVE_UPDATE_PHASES:
            try:
                history = json.loads(read_channel_file(self.channel / "status", "request-history.json", 512 * 1024))
                if not isinstance(history, list) or len(history) > 100:
                    raise ValueError("invalid_update_history")
                entry = next((entry for entry in history if entry.get("run", {}).get("id") == str(request_id)), None)
                if entry:
                    terminal = UpdateRun.model_validate(entry["run"])
                    if terminal.phase in {"succeeded", "failed"}:
                        run, operation = terminal, entry.get("operation")
                        failure = entry.get("failure") or {}
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return run, operation, failure

    def diagnostics(self, request_id: UUID) -> DiagnosticReport | None:
        run, operation, failure = self._recorded_run(request_id)
        if run is None:
            return None
        key = str(request_id)
        entries = [
            DiagnosticEntry(source="update", id=key, at=run.startedAt.isoformat(), stage=operation, state="queued"),
            DiagnosticEntry(source="update", id=key, at=run.finishedAt.isoformat() if run.finishedAt else None,
                            state=run.phase, stage=failure.get("stage"), code=failure.get("code")),
        ]
        entries.extend(DiagnosticEntry(source="update", id=key, stage=step.service, state=step.state) for step in run.steps)
        return DiagnosticReport(id=key, entries=entries)

    def request_status(self, request_id: UUID) -> UpdateRequestReceipt:
        from app.services.update_receipts import ReceiptStore
        store = ReceiptStore(self.channel / "requests")
        with store.locked():
            run, operation, _ = self._recorded_run(request_id)
            if run:
                run.message = redact_sensitive(run.message)
                for step in run.steps:
                    step.message = redact_sensitive(step.message)
                return UpdateRequestReceipt(requestId=request_id, state="finished" if run.phase in {"succeeded", "failed"} else "accepted",
                                            run=run, operation=operation)
            record = store.read(request_id)
            if record is None:
                # Cancel an unknown intent under the same lock as submission.
                # A POST arriving after this read can never execute this ID.
                store.write(request_id, {"state": "not_received"})
                return UpdateRequestReceipt(requestId=request_id, state="not_received")
            return UpdateRequestReceipt(requestId=request_id,
                state="not_received" if record.get('state') == 'not_received' else "unconfirmed")

    def submit(self, operation: UpdateOperation, services: Sequence[UpdateServiceID] | None = None,
               *, automatic: bool | None = None, request_id: UUID | None = None,
               plan_token: str | None = None, check_first: bool = False) -> UpdateAccepted:
        if request_id is None:
            return self._submit(operation, services, automatic=automatic, plan_token=plan_token,
                                check_first=check_first)
        from app.services.update_receipts import ReceiptStore
        store = ReceiptStore(self.channel / "requests")
        payload: dict[str, object] = {"operation": operation, "services": list(dict.fromkeys(services or [])), "automatic": automatic}
        if plan_token is not None:
            payload["planToken"] = plan_token
        if check_first:
            payload["checkFirst"] = True
        with store.locked():
            previous = store.read(request_id)
            if previous:
                if previous.get('state') == 'accepted' and previous.get('payload') == payload:
                    return UpdateAccepted(requestId=request_id)
                raise UpdateConflict("请求已取消或内容不一致，请重新发起")
            # Publish the intent before entering the existing durable mailbox.
            # Interruption here is ambiguous, never permission to resubmit.
            store.write(request_id, {"state": "prepared", "payload": payload})
            try:
                result = self._submit(operation, services, automatic=automatic, request_id=request_id,
                                      plan_token=plan_token, check_first=check_first)
            except (UpdateUnavailable, UpdateConflict, ValueError):
                store.write(request_id, {"state": "not_received"})
                raise
            store.write(request_id, {"state": "accepted", "payload": payload})
            return result

    def _submit(
        self, operation: UpdateOperation, services: Sequence[UpdateServiceID] | None = None,
        *, automatic: bool | None = None, request_id: UUID | None = None,
        plan_token: str | None = None, check_first: bool = False,
    ) -> UpdateAccepted:
        status = self.status()
        if not status.available:
            raise UpdateUnavailable(status.reason or "更新执行器不可用")
        if status.run and status.run.phase in ACTIVE_UPDATE_PHASES:
            raise UpdateConflict("已有更新正在进行")
        selected = list(dict.fromkeys(services or []))
        if check_first:
            if (operation != "update" or selected != ["automedia"] or plan_token is not None
                    or not any(item.id == "automedia" and item.method is not None for item in status.components)):
                raise UpdateUnavailable("当前更新服务不支持检查并更新")
        elif operation == "update":
            if plan_token is not None and (plan_token != status.planToken or selected != ["automedia"]):
                raise UpdatePlanChanged(INSTALL_PLAN_CHANGED)
            if selected == ["automedia"]:
                if ("planToken" in status.model_fields_set and status.planToken is None
                        and any(c.id == "automedia" and c.canUpdate and c.updateAvailable for c in status.components)):
                    raise UpdatePlanChanged("安装预览暂不可用，请重新检查更新。")
                plan_token = status.planToken
            else:
                plan_token = None
            allowed = {component.id for component in status.components
                       if component.canUpdate and component.id in MANAGED_UPDATE_SERVICES}
            if not selected or any(service not in allowed for service in selected):
                raise UpdateUnavailable("所选服务尚未配置可用的更新源")
        elif operation == "policy" and selected:
            if (set(selected) != SUITE_UPDATE_SERVICES or len(selected) != len(SUITE_UPDATE_SERVICES)
                    or status.suiteAutomatic is None):
                raise UpdateUnavailable("更新控制器尚不支持自建套件自动更新，请先一键更新。")
        request = UpdateRequest(
            id=request_id or uuid4(), operation=operation, services=selected,
            planToken=plan_token, checkFirst=check_first, automatic=automatic, createdAt=datetime.now(timezone.utc),
        )
        directory = os.open(self.channel / "requests", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        name = f".{request.id}.tmp"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w") as stream:
                    excluded = {"planToken"} if plan_token is None else set()
                    if not check_first:
                        excluded.add("checkFirst")
                    json.dump(request.model_dump(mode="json", exclude=excluded), stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                # A producer never overwrites a request which has not been consumed.
                os.link(name, "request.json", src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
                os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            except FileExistsError as exc:
                raise UpdateConflict("已有更新请求正在排队") from exc
            finally:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory)
        return UpdateAccepted(requestId=request.id)

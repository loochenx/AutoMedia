"""An unprivileged API bridge: no Docker access, shell commands or network I/O."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app.contracts.system_updates import (
    ACTIVE_UPDATE_PHASES, SystemUpdateView, UpdateAccepted, UpdateEnvelope,
    UpdateOperation, UpdateRequest, UpdateRun, UpdateRunDetails, UpdateServiceID,
)
from app.security import redact_sensitive
from app.update_channel import read_channel_file


class UpdateUnavailable(ValueError):
    pass


class UpdateConflict(ValueError):
    pass


class SystemUpdates:
    MAX_STATUS_BYTES = 64 * 1024

    def __init__(self, channel: Path):
        self.channel = channel

    def status(self, *, now: datetime | None = None) -> SystemUpdateView:
        try:
            if not self.channel.is_absolute() or self.channel.is_symlink():
                raise ValueError("invalid_update_channel")
            envelope = UpdateEnvelope.model_validate_json(
                read_channel_file(self.channel / "status", "current.json", self.MAX_STATUS_BYTES)
            )
            if envelope.heartbeatAt.tzinfo is None:
                raise ValueError("update_heartbeat_missing_timezone")
            age = ((now or datetime.now(timezone.utc)) - envelope.heartbeatAt).total_seconds()
            status = SystemUpdateView.model_validate(envelope.status.model_dump(exclude_unset=True))
            if envelope.protocol == 1:
                for component in status.components:
                    if component.id == "mediaauto":
                        component.canUpdate = False
                        component.reason = "自建套件更新需要初始化新版执行器"
            status.heartbeatAt = envelope.heartbeatAt
            status.connected = -10 <= age <= 60
            if not status.connected:
                status.available = False
                status.reason = "更新执行器已离线"
            if status.run:
                status.run.message = redact_sensitive(status.run.message)
            if status.reason:
                status.reason = redact_sensitive(status.reason)
            for component in status.components:
                if component.reason:
                    component.reason = redact_sensitive(component.reason)
            if status.available and not (status.run and status.run.phase in ACTIVE_UPDATE_PHASES):
                try:
                    pending = UpdateRequest.model_validate_json(
                        read_channel_file(self.channel / "requests", "request.json", 4096)
                    )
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

    def submit(
        self, operation: UpdateOperation, services: list[UpdateServiceID] | None = None,
        *, automatic: bool | None = None,
    ) -> UpdateAccepted:
        status = self.status()
        if not status.available:
            raise UpdateUnavailable(status.reason or "更新执行器不可用")
        if status.run and status.run.phase in ACTIVE_UPDATE_PHASES:
            raise UpdateConflict("已有更新正在进行")
        selected = list(dict.fromkeys(services or []))
        if operation == "update":
            allowed = {component.id for component in status.components if component.canUpdate}
            if not selected or any(service not in allowed for service in selected):
                raise UpdateUnavailable("所选服务尚未配置可用的更新源")
        request = UpdateRequest(
            id=uuid4(), operation=operation, services=selected,
            automatic=automatic, createdAt=datetime.now(timezone.utc),
        )
        directory = os.open(self.channel / "requests", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        name = f".{request.id}.tmp"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump(request.model_dump(mode="json"), stream)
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

"""An unprivileged API bridge: no Docker access, shell commands or network I/O."""

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.contracts.system_updates import (
    ACTIVE_UPDATE_PHASES, SystemUpdateStatus, UpdateAccepted, UpdateEnvelope,
    UpdateOperation, UpdateRequest, UpdateRun, UpdateServiceID,
)
from app.security import redact_sensitive


class UpdateUnavailable(ValueError):
    pass


class UpdateConflict(ValueError):
    pass


class SystemUpdates:
    MAX_STATUS_BYTES = 64 * 1024

    def __init__(self, channel: Path):
        self.channel = channel

    @staticmethod
    def _read(parent: Path, name: str, limit: int) -> bytes:
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                    raise ValueError("invalid_update_file")
                data = os.read(fd, limit + 1)
                if len(data) > limit:
                    raise ValueError("invalid_update_file")
                return data
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    def status(self, *, now: datetime | None = None) -> SystemUpdateStatus:
        try:
            if not self.channel.is_absolute() or self.channel.is_symlink():
                raise ValueError("invalid_update_channel")
            envelope = UpdateEnvelope.model_validate_json(
                self._read(self.channel / "status", "current.json", self.MAX_STATUS_BYTES)
            )
            if envelope.heartbeatAt.tzinfo is None:
                raise ValueError("update_heartbeat_missing_timezone")
            age = ((now or datetime.now(timezone.utc)) - envelope.heartbeatAt).total_seconds()
            status = envelope.status.model_copy(deep=True)
            if age < -10 or age > 60:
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
                        self._read(self.channel / "requests", "request.json", 4096)
                    )
                    status.run = UpdateRun(
                        id=pending.id, phase="queued", services=pending.services,
                        startedAt=pending.createdAt, message="更新请求已排队",
                    )
                except FileNotFoundError:
                    pass
            return status
        except (OSError, ValueError):
            return SystemUpdateStatus(available=False, reason="更新执行器未连接或状态不可用")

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

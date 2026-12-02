"""Public failure codes never include exception text, commands or private paths."""
import errno
import subprocess

from app.contracts.system_updates import INSTALL_PLAN_CHANGED, UpdateFailure, UpdateFailureCode, UpdatePhase, UpdateRun, UpdateStage
from nas_release import ReleaseBusy


MESSAGES: dict[UpdateFailureCode, str] = {
    "busy": "任务尚未结束，请稍后重试。",
    "storage_full": "空间不足，请释放存储后重试。",
    "permission_denied": "更新目录权限不足，请检查权限。",
    "download_failed": "镜像拉取失败，请检查网络和权限。",
    "timeout": "操作超时，请检查更新日志。",
    "verification_failed": "更新验证失败，请检查更新日志。",
    "deployment_changed": "部署配置已变，请重新检查。",
    "service_unhealthy": "服务未就绪，请检查更新日志。",
    "handover_failed": "控制器交接失败，请检查更新日志。",
    "recovery_failed": "恢复未完成，请检查更新日志。",
    "source_unavailable": "更新源未就绪，请重新检查。",
    "incompatible_release": "镜像套件不完整或不兼容，请重新检查。",
    "interrupted": "更新执行中断，请核对恢复结果。",
    "update_failed": "更新未完成，请检查更新日志。",
}


def failure_code(error: BaseException, phase: UpdatePhase) -> UpdateFailureCode:
    code: UpdateFailureCode = "update_failed"
    reason = error.args[0] if error.args and isinstance(error.args[0], str) else ""
    if reason == 'update_interrupted':
        code = 'interrupted'
    elif isinstance(error, ReleaseBusy) or reason == "idle_timeout":
        code = "busy"
    elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
        code = "storage_full"
    elif isinstance(error, PermissionError):
        code = "permission_denied"
    elif isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        code = "timeout"
    elif isinstance(error, subprocess.CalledProcessError) and isinstance(error.cmd, (list, tuple)) and "pull" in error.cmd:
        code = "download_failed"
    elif reason.startswith(("deployment_", "compose_", "生产镜像已变化", "上传源码已变化")):
        code = "deployment_changed"
    elif reason.startswith(("service_health_timeout", "主服务未就绪")):
        code = "service_unhealthy"
    elif reason.startswith(("catalog_", "release_image_", "release_relay_", "release_updater_", "suite_catalog_")):
        code = "incompatible_release"
    elif reason in {'unavailable_update_target', 'update_source_unavailable'}:
        code = "source_unavailable"
    elif phase == "recovering":
        code = "recovery_failed"
    elif phase == "handing_over":
        code = "handover_failed"
    elif phase in {"validating", "backing_up"}:
        code = "verification_failed"
    elif phase in {"pulling", "checking"}:
        code = "source_unavailable"
    return code


def failure_for(error: BaseException, run: UpdateRun, stage: UpdateStage | None) -> UpdateFailure:
    code = failure_code(error, run.phase)
    service = next((step.service for step in run.steps if step.state == "running"), None)
    if error.args == ("install_plan_changed",):
        return UpdateFailure(code="deployment_changed", message=INSTALL_PLAN_CHANGED, phase=run.phase)
    return UpdateFailure(code=code, message=MESSAGES[code], phase=run.phase, stage=stage, service=service)


class Delegated(BaseException):
    """The daemon must yield ownership, not mark the accepted request complete."""



class UpdateCancelled(Exception):
    """The owner stopped waiting for idle before any cutover."""

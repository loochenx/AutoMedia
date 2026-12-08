"""Update API and the bounded request protocol shared with its execution owner."""

from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _normalize_legacy_service_id(value: object) -> object:
    return "automedia" if value == "mediaauto" else value


# A receipt can identify an archived service. Only the managed set can be selected for new updates.
UpdateServiceID = Annotated[
    str, Field(pattern=r"^[a-z][a-z0-9-]{0,79}$"),
    BeforeValidator(_normalize_legacy_service_id),
]
ManagedUpdateServiceID = Literal["automedia", "pansou"]
MANAGED_UPDATE_SERVICES = frozenset(get_args(ManagedUpdateServiceID))
SUITE_UPDATE_SERVICES: frozenset[ManagedUpdateServiceID] = frozenset({"automedia"})
ReleaseChannel = Literal["stable", "beta"]
UpdateOperation = Literal["check", "update", "policy"]
UpdatePhase = Literal[
    "idle", "queued", "checking", "pulling", "waiting_idle", "backing_up",
    "validating", "updating", "restarting", "handing_over", "recovering", "cleaning", "succeeded", "failed",
]
ACTIVE_UPDATE_PHASES = frozenset({
    "queued", "checking", "pulling", "waiting_idle", "backing_up",
    "validating", "updating", "restarting", "handing_over", "recovering", "cleaning",
})


class UpdateModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdateComponent(UpdateModel):
    method: Literal["web", "backend", "nas"] | None = None
    id: UpdateServiceID
    name: str = Field(max_length=80)
    currentVersion: str = Field(max_length=160)
    latestVersion: str | None = Field(default=None, max_length=160)
    source: str = Field(max_length=256)
    updateAvailable: bool = False
    canUpdate: bool = False
    automatic: bool = False
    reason: str | None = Field(default=None, max_length=500)


class UpdateStep(UpdateModel):
    service: UpdateServiceID
    state: Literal["pending", "running", "succeeded", "failed", "recovered", "skipped"] = "pending"
    message: str = Field(default="", max_length=500)


class UpdateRun(UpdateModel):
    id: UUID
    phase: UpdatePhase
    services: list[UpdateServiceID] = Field(max_length=5)
    startedAt: AwareDatetime
    finishedAt: AwareDatetime | None = None
    message: str = Field(default="", max_length=500)
    targetVersion: str | None = Field(default=None, max_length=160)
    steps: list[UpdateStep] = Field(default_factory=list, max_length=5)


class SystemUpdateStatus(UpdateModel):
    available: bool
    reason: str | None = Field(default=None, max_length=500)
    checkedAt: AwareDatetime | None = None
    automatic: bool = True
    intervalHours: Literal[24] = 24
    components: list[UpdateComponent] = Field(default_factory=list, max_length=5)
    suiteVersion: str | None = Field(default=None, max_length=160)
    targetVersion: str | None = Field(default=None, max_length=160)
    run: UpdateRun | None = None


INSTALL_PLAN_CHANGED = "更新内容已变化，请核对新的安装预览后再更新。"
PlanToken = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class UpdateSelection(UpdateModel):
    planToken: PlanToken | None = None
    services: list[ManagedUpdateServiceID] = Field(min_length=1, max_length=5)
    checkFirst: bool = False

    @model_validator(mode="after")
    def valid_check_first(self):
        if self.checkFirst and (self.planToken is not None or self.services != ["automedia"]):
            raise ValueError("invalid_check_first")
        return self


class UpdatePolicy(UpdateModel):
    automatic: bool
    target: Literal["pansou", "suite"] = "pansou"
    channel: ReleaseChannel | None = None

    @model_validator(mode="after")
    def channel_is_manual_suite_policy(self):
        if self.channel is not None and (self.target != "suite" or self.automatic):
            raise ValueError("invalid_channel_policy")
        return self


class UpdateAccepted(UpdateModel):
    requestId: UUID


class UpdateRequest(UpdateModel):
    planToken: PlanToken | None = None
    checkFirst: bool = False
    id: UUID
    operation: UpdateOperation
    services: list[UpdateServiceID] = Field(default_factory=list, max_length=5)
    automatic: bool | None = None
    channel: ReleaseChannel | None = None
    createdAt: AwareDatetime

    @model_validator(mode="after")
    def valid_operation(self):
        if self.checkFirst and (self.operation != "update" or self.planToken is not None or self.services != ["automedia"]):
            raise ValueError("invalid_check_first")
        if self.planToken is not None and (self.operation != "update" or self.services != ["automedia"]):
            raise ValueError("invalid_install_plan")
        if self.operation == "update":
            valid = bool(self.services) and len(set(self.services)) == len(self.services) and self.automatic is None
        elif self.operation == "policy":
            valid = self.automatic is not None and (not self.services or (
                len(self.services) == len(SUITE_UPDATE_SERVICES) and set(self.services) == SUITE_UPDATE_SERVICES))
        else:
            valid = not self.services and self.automatic is None
        if self.channel is not None and (self.operation != "policy" or not self.services or self.automatic is not False):
            raise ValueError("invalid_channel_policy")
        if not valid:
            raise ValueError("invalid_update_operation")
        return self


class UpdateEnvelope(UpdateModel):
    protocol: Literal[1, 2] = 2
    heartbeatAt: AwareDatetime
    status: SystemUpdateStatus


UpdateStage = Literal[
    "image_backup", "data_backup", "candidate_migration", "normal_probe",
    "hold_probe", "cutover_backup", "migration", "startup",
]
UpdateFailureCode = Literal[
    "busy", "storage_full", "permission_denied", "download_failed", "timeout",
    "verification_failed", "deployment_changed", "service_unhealthy",
    "handover_failed", "recovery_failed", "source_unavailable", "incompatible_release", "interrupted", "update_failed",
]


class UpdateFailure(UpdateModel):
    code: UpdateFailureCode
    message: str = Field(max_length=300)
    phase: UpdatePhase
    stage: UpdateStage | None = None
    service: UpdateServiceID | None = None


class UpdateRunDetails(UpdateModel):
    schemaVersion: Literal[1] = 1
    runId: UUID
    operation: UpdateOperation | None = None
    phase: UpdatePhase
    stage: UpdateStage | None = None
    stageStartedAt: AwareDatetime | None = None
    updatedAt: AwareDatetime
    failure: UpdateFailure | None = None


class UpdateDrain(UpdateModel):
    tasks: int = Field(ge=0)
    jobs: int = Field(ge=0)


BlockerID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class UpdateBlockers(UpdateModel):
    taskIds: list[BlockerID] = Field(default_factory=list, max_length=5)
    jobIds: list[BlockerID] = Field(default_factory=list, max_length=5)


class UpdateIdleReport(UpdateDrain):
    blockers: UpdateBlockers


NasMigrationStage = Literal["inspect", "idle", "snapshot", "candidate", "checkpoint", "apply", "verify", "complete"]
NasMigrationCode = Literal[
    "legacy_database", "database_missing", "database_unreadable", "database_requires_newer_image", "busy",
    "candidate_schema_mismatch", "candidate_migration_changed_facts", "migration_checkpoint_mismatch",
    "live_migration_changed_facts", "migration_pending", "storage_full", "permission_denied", "migration_failed",
]


class NasMigrationReport(UpdateIdleReport):
    """Read-only preflight output and the durable receipt for an image migration."""
    schemaVersion: Literal[1] = 1
    targetRevision: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    targetVersion: Annotated[str, Field(pattern=r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-beta\.[a-f0-9]{12})?$", max_length=48)]
    holdImage: Annotated[str, Field(pattern=r"^(?:ghcr|docker)\.io/loochenx/automedia:(?:beta-)?hold-[a-f0-9]{40}$")]
    state: Literal["ready", "running", "blocked", "failed", "succeeded"]
    stage: NasMigrationStage
    code: NasMigrationCode | None = None
    nextStep: Literal["retry_target", "resume_target", "review_required"] | None = None
    pendingMigrations: list[Annotated[str, Field(pattern=r"^v[0-9]+_[a-z0-9_]+$", max_length=96)]] = Field(
        default_factory=list, max_length=256,
    )
    resumed: bool = False
    updatedAt: AwareDatetime


class UpdateInstallContext(UpdateModel):
    """Optional supervisor details published beside the old heartbeat and policy."""
    heartbeatAt: AwareDatetime
    planToken: PlanToken | None = None
    blockers: UpdateBlockers | None = None


class SystemUpdateView(SystemUpdateStatus):
    """HTTP-only projection; the v1/v2 channel envelope stays unchanged."""
    planToken: PlanToken | None = None
    blockers: UpdateBlockers | None = None
    canCancel: bool | None = None
    drain: UpdateDrain | None = None
    connected: bool = False
    heartbeatAt: AwareDatetime | None = None
    runDetails: UpdateRunDetails | None = None
    suiteAutomatic: bool | None = None
    releaseChannel: ReleaseChannel | None = None
    nasMigration: NasMigrationReport | None = None


class UpdatePolicyMetadata(UpdateModel):
    """Optional owner capabilities, paired with the unchanged channel heartbeat."""
    schemaVersion: Literal[1] = 1
    heartbeatAt: AwareDatetime
    suiteAutomatic: bool
    canCancel: bool | None = None
    drain: UpdateDrain | None = None
    releaseChannel: ReleaseChannel | None = None


class UpdateRequestReceipt(UpdateModel):
    requestId: UUID
    state: Literal["not_received", "accepted", "finished", "unconfirmed"]
    run: UpdateRun | None = None
    operation: UpdateOperation | None = None

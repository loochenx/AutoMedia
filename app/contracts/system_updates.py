"""Update API and the bounded request protocol shared with its execution owner."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

UpdateServiceID = Literal["mediaauto", "drivemby-agent", "drivemby-size-relay", "pansou"]
UpdateOperation = Literal["check", "update", "policy"]
UpdatePhase = Literal[
    "idle", "queued", "checking", "pulling", "waiting_idle", "backing_up",
    "validating", "updating", "restarting", "cleaning", "succeeded", "failed",
]
ACTIVE_UPDATE_PHASES = frozenset({
    "queued", "checking", "pulling", "waiting_idle", "backing_up",
    "validating", "updating", "restarting", "cleaning",
})


class UpdateModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdateComponent(UpdateModel):
    id: UpdateServiceID
    name: str = Field(max_length=80)
    currentVersion: str = Field(max_length=160)
    latestVersion: str | None = Field(default=None, max_length=160)
    source: str = Field(max_length=256)
    updateAvailable: bool = False
    canUpdate: bool = False
    automatic: bool = False
    reason: str | None = Field(default=None, max_length=500)


class UpdateRun(UpdateModel):
    id: UUID
    phase: UpdatePhase
    services: list[UpdateServiceID] = Field(max_length=4)
    startedAt: AwareDatetime
    finishedAt: AwareDatetime | None = None
    message: str = Field(default="", max_length=500)


class SystemUpdateStatus(UpdateModel):
    available: bool
    reason: str | None = Field(default=None, max_length=500)
    checkedAt: AwareDatetime | None = None
    automatic: bool = True
    intervalHours: Literal[24] = 24
    components: list[UpdateComponent] = Field(default_factory=list, max_length=4)
    run: UpdateRun | None = None


class UpdateSelection(UpdateModel):
    services: list[UpdateServiceID] = Field(min_length=1, max_length=4)


class UpdatePolicy(UpdateModel):
    automatic: bool


class UpdateAccepted(UpdateModel):
    requestId: UUID


class UpdateRequest(UpdateModel):
    id: UUID
    operation: UpdateOperation
    services: list[UpdateServiceID] = Field(default_factory=list, max_length=4)
    automatic: bool | None = None
    createdAt: AwareDatetime

    @model_validator(mode="after")
    def valid_operation(self):
        if self.operation == "update":
            valid = bool(self.services) and len(set(self.services)) == len(self.services) and self.automatic is None
        elif self.operation == "policy":
            valid = not self.services and self.automatic is not None
        else:
            valid = not self.services and self.automatic is None
        if not valid:
            raise ValueError("invalid_update_operation")
        return self


class UpdateEnvelope(UpdateModel):
    protocol: Literal[1] = 1
    heartbeatAt: AwareDatetime
    status: SystemUpdateStatus

"""Typed, side-effect free manual wash planning contract. No request is a permit."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


WashGoal = Literal["4k_hdr10_hevc", "1080p_sdr_hevc"]
WashScope = Literal["season", "series", "movie"]
WashMode = Literal["recommended", "custom"]
SourceID = Annotated[str, Field(min_length=1, max_length=150)]


class WashWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["movie", "tv"]
    tmdbId: int = Field(gt=0, le=2**31 - 1)
    scope: WashScope
    season: int | None = Field(default=None, ge=0, le=9999)
    goal: WashGoal | None = None
    mode: WashMode = "recommended"
    sourceIds: list[SourceID] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def validate_scope(self):
        if (self.kind == "movie") != (self.scope == "movie") or (self.season is not None) != (
            self.scope == "season"
        ):
            raise ValueError("请明确作品和本次范围")
        if self.sourceIds and (
            self.mode != "custom"
            or self.goal is None
            or len(set(self.sourceIds)) != len(self.sourceIds)
        ):
            raise ValueError("请选择本次目标和不同的资源")
        return self


class WashQuality(BaseModel):
    label: str
    count: int


class WashInventory(BaseModel):
    present: int
    missing: int | None
    unverified: int
    quality: list[WashQuality]


class WashSource(BaseModel):
    id: str
    name: str
    action: Literal["acquire", "reuse"]
    evidence: Literal["verified", "declared"]
    episodes: list[str]
    additionalBytes: int


class WashGroup(BaseModel):
    sourceId: str
    episodeKeys: list[str]
    additionalBytes: int


WashUnavailable = Literal[
    "goal_required", "inventory_unavailable", "no_eligible_source", "select_source"
]


WashRetainedReason = Literal[
    "inventory_unknown",
    "specs_unverified",
    "ownership_unverified",
    "active_batch",
    "goal_required",
    "goal_met",
    "quality_protected",
    "no_eligible_source",
    "not_selected",
    "original_request_unconfirmed",
    "original_receipt_unconfirmed",
]


class WashRetainedMember(BaseModel):
    episodeKey: str
    reason: WashRetainedReason


class WashPlan(BaseModel):
    episodeKeys: list[str]
    retained: int
    additionalBytes: int
    groups: list[WashGroup]
    unavailableReason: WashUnavailable | None
    retainedMembers: list[WashRetainedMember] = Field(default_factory=list)
    missingEpisodeKeys: list[str] | None = None


class WashWorkspace(BaseModel):
    kind: Literal["movie", "tv"]
    tmdbId: int
    scope: WashScope
    season: int | None
    seasons: list[int]
    goal: WashGoal | None
    mode: WashMode
    inventory: WashInventory
    sources: list[WashSource]
    plan: WashPlan
    canExecute: Literal[False] = False
    planHash: str


Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
OperationID = Annotated[str, Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
WashPreviewUnavailable = Literal[
    "execution_disabled",
    "acquisition_not_ready",
    "insufficient_evidence",
    "active_batch",
    "account_blocked",
    "budget_exceeded",
]


class WashPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    workspace: WashWorkspaceRequest
    expectedPlanHash: Hash
    maxAdditionalBytes: int = Field(ge=0, le=2**53 - 1)
    deadlineHours: Literal[6, 12, 24, 72] = 24


class WashPreview(BaseModel):
    previewId: str
    intentHash: Hash
    expiresAt: str
    deadlineAt: str
    workspace: WashWorkspace
    maxAdditionalBytes: int
    protectionUntil: str | None = None
    canConfirm: bool
    unavailableReason: WashPreviewUnavailable | None


class WashConsent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    previewId: str = Field(min_length=32, max_length=16000)
    intentHash: Hash
    operationId: OperationID
    confirm: Literal[True]


class WashCancel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operationId: OperationID
    confirm: Literal[True]


WashMemberState = Literal[
    "queued", "running", "waiting", "review", "completed", "failed", "cancelled"
]
WashBatchState = Literal[
    "queued", "running", "waiting", "completed", "partial", "cancelled", "failed"
]


class WashCounts(BaseModel):
    total: int
    queued: int
    running: int
    waiting: int
    review: int
    completed: int
    failed: int
    cancelled: int


class WashBatchMember(BaseModel):
    episodeKey: str
    state: WashMemberState
    reason: str | None
    decisionId: str | None
    canRestore: bool
    receiptId: str | None
    restoreReason: str | None = None


class WashBatchReceipt(BaseModel):
    id: str
    batchType: Literal["upgrade", "undo"] = "upgrade"
    originBatchId: str | None = None
    kind: Literal["movie", "tv"]
    tmdbId: int
    scope: WashScope
    season: int | None
    goal: WashGoal
    mode: WashMode
    createdAt: str
    deadlineAt: str
    state: WashBatchState
    counts: WashCounts
    members: list[WashBatchMember]
    additionalBytes: int
    maxAdditionalBytes: int
    protectionUntil: str | None
    canCancel: bool


class WashBatchPage(BaseModel):
    items: list[WashBatchReceipt]


class WashCancelReceipt(BaseModel):
    batchId: str
    operationId: str
    stopped: int
    activeRemaining: int
    queuedRemaining: int
    outcome: Literal["stopped", "nothing_to_stop"]
    recordedAt: str
    batch: WashBatchReceipt


WashSourceCheckUnavailable = Literal[
    "execution_disabled",
    "acquisition_disabled",
    "target_unavailable",
    "account_blocked",
    "check_in_progress",
    "cooldown",
    "account_unavailable",
]


class WashCatalogSource(BaseModel):
    id: Hash
    name: str
    possibleEpisodes: int
    canCheck: bool
    disabledReason: WashSourceCheckUnavailable | None


class WashCatalogSources(BaseModel):
    items: list[WashCatalogSource]
    limited: bool


class WashManifestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    workspace: WashWorkspaceRequest
    sourceId: Hash
    operationId: OperationID
    confirm: Literal[True]


class WashManifestResult(BaseModel):
    state: Literal["ready"]
    expiresAt: str
    verifiedEpisodes: int


class WashDecision(BaseModel):
    id: str
    batchId: str
    memberId: str
    kind: Literal["movie", "tv"]
    tmdbId: int
    title: str
    episodeKey: str
    requestedGoal: WashGoal
    originalLabel: str
    actualLabel: str
    canAccept: bool
    canKeep: bool
    expiresAt: str
    decisionHash: Hash
    state: Literal["review", "accepted", "kept", "unavailable"]
    receiptId: str | None


class WashDecisionCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operationId: OperationID
    decisionHash: Hash
    choice: Literal["accept", "keep"]
    confirm: Literal[True]


class WashDecisionReceipt(BaseModel):
    operationId: str
    batchId: str
    memberId: str
    choice: Literal["accept", "keep"]
    recordedAt: str
    batch: WashBatchReceipt


class WashUndoMember(BaseModel):
    episodeKey: str
    receiptId: str | None
    eligible: bool
    reason: str | None


class WashUndoPreview(BaseModel):
    previewId: str
    intentHash: Hash
    expiresAt: str
    deadlineAt: str
    canConfirm: bool
    eligible: int
    total: int
    members: list[WashUndoMember]

"""Canonical transport models shared by live routes and offline client generation.

Omitted optional keys remain omitted with response_model_exclude_unset=True. Extra
historical columns survive serialization; critical identities and states are typed.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.assets import InventoryBlockReason
from app.contracts.subscriptions import SubscriptionSourcePreference
from app.domain import TaskState

from .episode_api import NativeEpisodeOutput

JobState = Literal["queued", "running", "waiting_user", "waiting_resource", "waiting_retry", "succeeded", "completed", "adopted", "failed", "cancelled"]
JobFunction = Literal["search", "transfer", "organize", "strm", "delivery", "sync", "system"]
JobModule = Literal["media", "resources", "sync", "system"]
AssetPresence = Literal["present", "missing_candidate", "missing_confirmed"]


class TransportModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class SubscriptionInventoryBlock(TransportModel):
    reason: InventoryBlockReason
    rootId: str | None = None
    lastCompleteAt: str | None = None
    reconcileJobId: str | None = None


class Pan115Connection(BaseModel):
    credentialConfigured: bool
    credentialValid: bool | None
    circuitState: str
    circuitUntil: str | None


class ConnectionStatus(BaseModel):
    pan115: list[Pan115Connection]


class Failure(TransportModel):
    code: str | None = None
    message: str | None = None


class ResourceWait(TransportModel):
    reason: Literal["no_verified_resource", "source_numbering", "link_backoff"]
    nextSearchAt: str | None = None
    retryAt: str | None = None


class TaskStatus(TransportModel):
    completionPolicy: str | None = None
    businessStage: str | None = None
    assetDeliveryStatus: str | None = None
    assetDeliveredAt: str | None = None
    assetDeliveryReason: str | None = None
    deliveryHeld: bool = False
    deliveryHoldCode: str | None = None
    deliveryHoldReason: str | None = None
    deliveryHeldAt: str | None = None
    episodeHeld: bool = False
    episodeHoldReason: Literal["scheduled", "unknown"] | None = None


class TaskResponse(TaskStatus):
    id: str
    subscriptionId: str
    tmdbId: int
    mediaKind: Literal["movie", "tv"]
    title: str
    season: int
    episode: int
    episodeOutput: NativeEpisodeOutput | None = None
    state: TaskState
    retryable: bool
    createdAt: str
    updatedAt: str
    completedAt: str | None = None
    nextRunAt: str | None = None
    failureStage: str | None = None
    failureCode: str | None = None
    failureDetail: str | None = None


class TransferredFile(TransportModel):
    fileId: str
    name: str
    size: int


class ConfirmedTransferPack(TransportModel):
    resourceId: str
    title: str
    canReuse: bool = False


class TransferObservationView(BaseModel):
    confirmed: Literal["processing","completed","failed"] | None
    confirmedAt: str | None
    availability: Literal["available","no_request","unbound","protected","checking","cooldown","resolved"]
    scopeKey: str | None
    latest: Literal["checking","processing","completed","failed","unconfirmed","protected","unavailable","changed"] | None
    checkedAt: str | None


class TransferObservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operationId: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")
    scopeKey: str = Field(pattern=r"^[a-f0-9]{64}$")


class EpisodeTransferFacts(BaseModel):
    linkedTransferId: str | None = None
    cloudObservedAt: str | None = None
    scope: Literal["request", "no_linked_request"]
    submission: Literal["prepared", "accepted", "rejected", "unknown"]
    reason: Literal["prepared", "response", "duplicate", "refused", "unconfirmed", "target_conflict"]
    cloud: Literal["processing", "completed", "failed", "unknown"]
    receiptAt: str | None
    lastProviderState: Literal["pending", "processing", "queued", "failed", "completed"] | None
    lastProviderAt: str | None
    fileIdentity: Literal["matched", "excludes_episode", "conflict", "unknown"]
    inventory: Literal["present", "missing", "unverified"]
    inventoryCheckedAt: str | None


class TransferFileCheckOutcome(TransportModel):
    status: Literal["pending", "failed", "unknown", "temporary"]
    providerStatus: str | None = None
    reason: str
    checkedAt: str
    attempts: int
    finished: bool


class TransferRecoveryReview(TransportModel):
    confirmableFileIds: list[str] | None = None
    taskId: str
    taskVersion: str
    transferId: str | None
    transferVersion: str | None
    status: Literal["ready", "choose_file", "choose_source", "reconcile", "blocked", "adopt_existing"]
    reason: str
    reasonCode: str
    suggestedFileId: str | None = None
    localAssetId: str | None = None
    localAssetVersionId: str | None = None
    canReplaceSource: bool = False
    canRecheckFiles: bool = False
    confirmedPacks: list[ConfirmedTransferPack] = Field(default_factory=list)
    fileCheckOutcome: TransferFileCheckOutcome | None = None


FileReviewOperation = Literal["confirm-file", "adopt-existing", "replace-source"]


class FileReviewRejection(BaseModel):
    outcome: Literal["not_submitted"]
    taskId: str
    operation: FileReviewOperation
    requestId: str


class FileReviewConflict(BaseModel):
    detail: str
    # Most errors do not prove dispatch was refused. Field omission is intentional.
    reviewRejection: FileReviewRejection | None = None


class ExactPriorFilePreflight(TransportModel):
    # Local eligibility is NOT authorization, a cloud observation, or delivery.
    localCandidate: bool
    canImport: Literal[False]
    reasonCode: Literal["no_local_candidate", "placeholder_changed",
                        "original_account_unproven", "exact_reader_unavailable"]
    reason: str


class TransferRemoteCheck(TransportModel):
    status: Literal["not_found", "incomplete", "unconfirmed", "matched", "unmatched"]
    reason: str
    fileCount: int
    directoryCount: int
    truncated: bool
    matchedFileId: str | None = None
    matchedFileName: str | None = None
    providerSubmissionConfirmed: bool = False
    reuseToken: str | None = None


class TransferFileReviewTask(TransportModel):
    taskId: str
    subscriptionId: str
    title: str
    season: int
    episode: int
    episodeOutput: NativeEpisodeOutput | None = None


class TransferFilePage(TransportModel):
    files: list[TransferredFile]
    recovery: TransferRecoveryReview
    remoteCheck: TransferRemoteCheck | None = None
    relatedFileTasks: list[TransferFileReviewTask] = Field(default_factory=list)


class JobProgress(TransportModel):
    type: Literal["none", "count", "steps", "indeterminate"]
    current: int
    total: int | None = None
    percent: int | float | None = None
    unit: str | None = None


class EpisodeWork(BaseModel):
    jobId: str
    kind: Literal["search", "review"]
    state: JobState
    updatedAt: str
    nextRunAt: str | None = None
    result: str | None = None
    resultScope: Literal["channels"] | None = None


class JobSummary(TaskStatus):
    watchReason: str | None = None
    canReviewHeldTransfer: bool | None = None
    id: str
    module: JobModule
    function: JobFunction | None = None
    functionLabel: str | None = None
    kind: str
    title: str
    source: str
    state: JobState
    stage: str | None = None
    progress: JobProgress | None = None
    createdAt: str
    startedAt: str | None = None
    updatedAt: str
    completedAt: str | None = None
    nextRunAt: str | None = None
    canRetry: bool
    canCancel: bool
    cancelRequested: bool
    error: Failure | None = None
    resourceWait: ResourceWait | None = None
    subscriptionId: str | None = None
    season: int | None = None
    episode: int | None = None
    domainTaskId: str | None = None
    pipelineState: TaskState | None = None
    canSelectCandidate: bool = False
    transferState: str | None = None
    providerState: str | None = None
    providerCode: str | None = None
    providerReceiveId: str | None = None
    providerProgress: int | float | None = None
    providerMessage: str | None = None
    targetDir: str | None = None
    receiveDirectory: str | None = None
    historicalTransfer: bool = False
    elapsedSeconds: int | float | None = None
    nextCheckAt: str | None = None
    lastReceiveCheckedAt: str | None = None
    receiveCheckCount: int | None = None
    unconfirmedChecks: int | None = None
    sharedTransfer: bool = False
    relatedEpisodeCount: int | None = None
    canResubmit: bool = False
    shareUrl: str | None = None
    transferUrl: str | None = None
    accessCode: str | None = None
    accessCodeState: str | None = None
    accessCodeReviewRequired: bool = False
    resourceId: str | None = None
    transferType: str | None = None
    transferLabel: str | None = None


class JobEvent(TransportModel):
    id: str
    stage: str | None = None
    fromState: str | None = None
    toState: str | None = None
    detail: str | None = None
    progressCurrent: int | None = None
    progressTotal: int | None = None
    shareUrl: str | None = None
    accessCode: str | None = None
    resourceId: str | None = None
    shareHash: str | None = None
    createdAt: str


class JobRelation(TransportModel):
    type: str
    id: str
    title: str
    relation: str


class LaterOperationRun(TransportModel):
    jobId: str
    completedAt: str


class JobDetail(JobSummary):
    laterSuccess: LaterOperationRun | None = None
    nextOperationAt: str | None = None
    episodeWork: EpisodeWork | None = None
    canSearchGap: bool = False
    episodeReviewResult: str | None = None
    events: list[JobEvent]
    children: list[JobRelation]
    relatedTasks: list[JobRelation]
    episodeOutput: NativeEpisodeOutput | None = None


class JobPage(TransportModel):
    items: list[JobSummary]
    nextCursor: str | None = None
    total: int | None = None


class JobTrack(TransportModel):
    items: list[JobSummary]
    missingIds: list[str]


class ClearFailedResponse(TransportModel):
    deletedJobs: int
    hiddenMediaTasks: int


class JobCounts(TransportModel):
    queued: int
    running: int
    waitingUser: int
    waitingResource: int
    waitingRetry: int
    failed: int
    succeeded: int
    cancelled: int


class JobQueueBucket(TransportModel):
    queued: int
    running: int
    oldestWaitSeconds: int | float


class JobSummaryResponse(TransportModel):
    decisionInbox: bool | None = None
    decisionDeepLinks: bool | None = None
    modules: dict[JobModule, JobCounts]
    functions: dict[JobFunction, JobCounts]
    queue: dict[JobFunction, JobQueueBucket]
    watchFunctions: dict[JobFunction, int] | None = None
    humanFunctions: dict[JobFunction, int] | None = None
    historyFunctions: dict[JobFunction, int] | None = None
    attentionCount: int
    clearableCount: int
    clearableFailedCount: int


class SubscriptionResponse(TransportModel):
    id: str
    title: str
    tmdbId: int
    kind: Literal["movie", "tv"]
    season: int | None = None
    # SQLite's existing wire representation is numeric; bool is also accepted
    # for alternate repository implementations without changing either value.
    enabled: bool | Literal[0, 1]
    createdAt: str
    archivedAt: str | None = None
    originalTitle: str | None = None
    aliases: str | None = None
    category: str | None = None
    quality: str | None = None
    resolution: str | None = None
    preferredSource: SubscriptionSourcePreference | None = None
    bestVersion: bool | Literal[0, 1] = False
    startEpisode: int | None = None
    posterPath: str | None = None
    posterURL: str | None = None
    releaseDate: str | None = None
    firstAirDate: str | None = None
    lastReconciledAt: str | None = None


SubscriptionStatus = Literal["not_in_library", "partial", "complete", "ended", "current_complete"]


class SubscriptionListItem(SubscriptionResponse):
    status: SubscriptionStatus | None = None
    taskCount: int
    activeTaskCount: int
    missingCount: int | None = None
    expectedCount: int | None = None
    presentCount: int | None = None
    inventoryState: Literal["current", "previous", "unavailable"] | None = None
    inventoryBlock: SubscriptionInventoryBlock | None = None


class EpisodeAlias(TransportModel):
    season: int
    episode: int


class EpisodeDeliveryReceipt(BaseModel):
    receiptId: str
    verifiedAt: str


class DeliveryEpisodeCoordinate(BaseModel):
    season: int
    episode: int


class SubscriptionDeliveryBatch(BaseModel):
    episodes: list[DeliveryEpisodeCoordinate]


class SubscriptionEpisode(TransportModel):
    watchReason: str | None = None
    numberingWarning: str | None = None
    episodeWork: EpisodeWork | None = None
    season: int
    episode: int
    episodeOutput: NativeEpisodeOutput | None = None
    title: str | None = None
    aliases: list[EpisodeAlias] = Field(default_factory=list)
    airDate: str | None = None
    aired: bool
    airState: Literal["unknown", "scheduled", "due"] = "unknown"
    airEvidence: Literal["tmdb_schedule"] = "tmdb_schedule"
    inventoryState: Literal["present", "missing", "unknown"] = "missing"
    previousInventoryState: Literal["present", "missing"] | None = None
    status: TaskState | Literal["not_in_library", "not_aired", "air_date_unknown"]
    taskId: str | None = None
    pipelineState: TaskState | None = None
    function: str | None = None
    functionLabel: str | None = None
    deliveryHeld: bool = False
    deliveryHoldReason: str | None = None
    failureStage: str | None = None
    retryable: bool
    canRetry: bool
    canCancel: bool
    canSelectCandidate: bool
    canResearch: bool
    canConfirmFile: bool
    failure: Failure | None = None
    resourceWait: ResourceWait | None = None
    deliveryReceipt: EpisodeDeliveryReceipt | None = None


class ResourceRefresh(TransportModel):
    lastEvaluatedAt: str | None = None
    lastStartedAt: str | None = None
    lastCompletedAt: str | None = None
    lastResult: str | None = None
    lastSkipReason: str | None = None
    nextEligibleAt: str | None = None
    lastJobId: str | None = None
    lastErrorCode: str | None = None


class SubscriptionDetail(SubscriptionResponse):
    status: SubscriptionStatus | None = None
    episodes: list[SubscriptionEpisode]
    tasks: list[TaskResponse]
    activeTaskCount: int
    prewarm: dict[str, Any] | None = None
    resourceRefresh: ResourceRefresh | None = None
    expectedCount: int | None = None
    presentCount: int | None = None
    missingCount: int | None = None
    inventoryState: Literal["current", "previous", "unavailable"] | None = None
    inventoryBlock: SubscriptionInventoryBlock | None = None
    movieTask: SubscriptionEpisode | None = None
    initialReconcileState: JobState | None = None
    deliveryBatches: list[SubscriptionDeliveryBatch] | None = None


class SubscriptionHistory(TransportModel):
    items: list[TaskResponse]
    nextOffset: int | None


class InventoryScan(TransportModel):
    id: str
    status: Literal["running", "staged", "published", "rejected", "failed", "delivery", "incomplete", "cancelled", "abandoned"]
    reason: str | None = None
    startedAt: str
    finishedAt: str | None = None


class InventorySchedule(TransportModel):
    enabled: bool | Literal[0, 1]
    intervalSeconds: int
    nextScanAt: str | None = None


class LocalMutationConflict(TransportModel):
    id: str
    relativePath: str
    operation: Literal["write", "delete"]
    errorCode: str | None = None
    updatedAt: str


class LocalChanges(TransportModel):
    pendingCount: int = Field(ge=0)
    recentConflicts: list[LocalMutationConflict] = Field(max_length=20)


class InventoryRoot(TransportModel):
    id: str
    path: str
    health: Literal["initializing", "healthy", "incomplete", "unavailable", "needs_review"]
    reason: str | None = None
    inventoryState: Literal["initializing", "current", "stale", "unknown"]
    counts: dict[str, int]
    quarantinedCount: int
    issueCount: int
    publishedScanId: str | None = None
    latestScan: InventoryScan | None = None
    lastCompleteAt: str | None = None
    isFresh: bool
    schedule: InventorySchedule
    localChanges: LocalChanges | None = None


class InventoryJob(TransportModel):
    id: str
    kind: str
    targetId: str | None = None
    state: JobState


class InventoryOverview(TransportModel):
    inventorySource: Literal["filesystem"] | None = None
    configuredPath: str
    roots: list[InventoryRoot]
    activeJobs: list[InventoryJob]
    recentJobs: list[InventoryJob]


class AssetIdentity(TransportModel):
    kind: Literal["movie", "tv"]
    tmdbId: int
    season: int | None = None
    episode: int | None = None


class AssetObservationResponse(TransportModel):
    path: str
    sha256: str
    status: Literal["verified", "foreign", "unsigned", "unidentified", "invalid", "unknown_signature", "unverified", "external", "signature_unchecked"]
    identity: AssetIdentity | None
    ownership: str | None = None
    identitySource: str | None = None


class AssetProvenance(TransportModel):
    kind: Literal["subscription_delivery", "manual_import", "local_scan"]
    recordId: str
    observedAt: str | None = None
    taskId: str | None = None
    jobId: str | None = None


class InventoryAsset(TransportModel):
    id: str
    versionId: str
    state: AssetPresence
    observation: AssetObservationResponse
    provenance: list[AssetProvenance] = Field(default_factory=list)
    episodeOutput: NativeEpisodeOutput | None = None


class InventoryAssetPage(TransportModel):
    root: InventoryRoot
    total: int
    items: list[InventoryAsset]


class InventoryVersion(TransportModel):
    id: str
    scanId: str
    createdAt: str
    observation: AssetObservationResponse
    provenance: list[AssetProvenance] = Field(default_factory=list)

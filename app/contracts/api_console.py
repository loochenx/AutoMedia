"""Console route transport models shared by live routes and offline client generation.

All models inherit from TransportModel (extra="allow") and routes declare
response_model_exclude_unset=True so omitted optional keys remain omitted,
explicit nulls remain null, and extra fields pass through untouched.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.contracts.api_responses import (
    Failure,
    JobProgress,
    JobState,
    TaskResponse,
    TransportModel,
)


# ---------------------------------------------------------------------------
# Common & async responses
# ---------------------------------------------------------------------------


class StatusResult(TransportModel):
    status: str
    message: str | None = None


class AsyncJobAccepted(TransportModel):
    jobId: str
    state: str | None = None
    deduplicated: bool | None = None


# ---------------------------------------------------------------------------
# Integrations / Cloud Drives (115)
# ---------------------------------------------------------------------------


class Pan115Capabilities(TransportModel):
    account: str
    files: str
    folders: str
    receiveHistory: str
    shareReceive: str


class DriveItem(TransportModel):
    id: str
    name: str
    kind: str
    isDefault: bool | Literal[0, 1]
    createdAt: str
    cookieConfigured: bool
    tokenConfigured: bool
    credentialValid: bool | None = None
    loginApp: str | None = None
    credentialSource: str | None = None
    userAgentConfigured: bool | None = None
    capabilities: Pan115Capabilities | None = None
    capabilityCheckedAt: str | None = None
    capabilityErrorCode: str | None = None


class DriveMutationResult(TransportModel):
    status: str
    cookieConfigured: bool | None = None
    loginApp: str | None = None


class DriveTestResult(TransportModel):
    ok: bool
    credentialValid: bool | None = None
    capabilities: Pan115Capabilities | None = None
    checkedAt: str | None = None
    lastErrorCode: str | None = None
    loginApp: str | None = None


class DriveCapabilitiesResult(TransportModel):
    credentialValid: bool | None = None
    loginApp: str | None = None
    credentialSource: str | None = None
    userAgentConfigured: bool | None = None
    capabilities: Pan115Capabilities | None = None
    lastErrorCode: str | None = None
    checkedAt: str | None = None
    nextCheckAt: str | None = None


class DriveTransferTestResult(TransportModel):
    ok: bool
    transferType: str | None = None
    transferLabel: str | None = None
    transferState: str | None = None
    providerState: str | None = None
    providerCode: str | None = None
    providerReceiveId: str | None = None
    providerProgress: int | float | None = None
    providerMessage: str | None = None
    targetCid: str | None = None
    canResubmit: bool | None = None


class Pan115RiskItem(TransportModel):
    driveId: str
    credentialValid: bool | Literal[0, 1] | None = None
    circuitState: str | None = None
    circuitUntil: str | None = None
    queueDepth: int | None = None
    lastRequestAt: str | None = None
    lastErrorCode: str | None = None
    updatedAt: str | None = None


class Pan115FolderItem(TransportModel):
    cid: str
    name: str
    pid: str | None = None


class Pan115FolderPathItem(TransportModel):
    cid: str
    name: str


class Pan115FolderPage(TransportModel):
    currentCid: str
    currentPath: str
    driveId: str | None = None
    driveName: str | None = None
    folders: list[Pan115FolderItem] = Field(default_factory=list)
    crumbs: list[Pan115FolderPathItem]


class Pan115QrToken(TransportModel):
    uid: str
    time: int | str
    sign: str
    app: str
    qrcodeUrl: str | None = None


class Pan115QrStatus(TransportModel):
    status: str
    message: str | None = None


class Pan115QrCookieDrive(TransportModel):
    id: str
    name: str
    kind: str
    cookieConfigured: bool
    loginApp: str | None = None
    credentialSource: str | None = None


class Pan115QrCookieResult(TransportModel):
    status: str
    drive: Pan115QrCookieDrive
    message: str | None = None


# ---------------------------------------------------------------------------
# Settings & Player Subscriptions
# ---------------------------------------------------------------------------


class SettingsInventoryConfig(TransportModel):
    source: Literal["filesystem"] = "filesystem"
    rootId: str | None = None
    bindingVersion: int | None = None


class SettingsResponse(TransportModel):
    inventory: SettingsInventoryConfig | None = None
    assetDelivery: dict[str, Any] | None = None
    drivembyObservation: dict[str, Any] | None = None
    drivembyConnectionConfigured: bool | None = None
    tmdbAPIKeyConfigured: bool
    redirectBaseURL: str
    tmdbAPIBaseURL: str
    tmdbAPIBaseURLChoices: list[str]
    tmdbUseProxy: bool
    pansouAPIAddress: str | None = None
    pansouTokenConfigured: bool
    monitoredTgChannels: str | None = None
    strReplaceRules: list[dict[str, Any]]
    httpProxy: str | None = None
    tempDir: str | None = None
    targetDir: str | None = None
    localMediaRoot: str | None = None
    enableTgNotify: bool
    enableTgIntake: bool
    tgBotTokenConfigured: bool
    tgChatId: str | None = None
    telegramUserAPIConfigured: bool
    resourcePrewarmScope: str
    organizeDedupeRule: str
    jobRetentionDays: int
    taskEventRetentionDays: int
    logBufferSize: int


class SettingsSaveResult(TransportModel):
    status: Literal["ok", "warning"]
    message: str | None = None


class ServiceTestResult(TransportModel):
    status: str
    message: str


class PansouTestResult(ServiceTestResult):
    authEnabled: bool
    channelCount: int
    pluginCount: int


class PlayerSubscriptionSettingsResponse(TransportModel):
    name: str
    username: str
    enabled: bool
    allowRemove: bool
    tokenLifetimeDays: int


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


class TelegramAccountState(TransportModel):
    configured: bool | None = None
    status: str | None = None
    displayName: str | None = None
    username: str | None = None
    qrExpiresAt: str | None = None
    floodWaitUntil: str | None = None
    lastErrorCode: str | None = None
    updatedAt: str | None = None
    channelHealth: str | None = None
    channelCount: int | None = None
    channelErrorCount: int | None = None
    channelRetryingCount: int | None = None
    lastChannelErrorCode: str | None = None
    lastSuccessAt: str | None = None
    lastAttemptAt: str | None = None
    nextRetryAt: str | None = None
    consecutiveFailures: int | None = None
    lastFailureCode: str | None = None


class TelegramChannelPreview(TransportModel):
    status: str | None = None
    title: str | None = None
    username: str | None = None
    channelId: str | int | None = None
    display: str | None = None
    canSave: bool | None = None


class TelegramChannelItem(TransportModel):
    id: str
    channelId: str | int | None = None
    title: str | None = None
    username: str | None = None
    category: str | None = None
    trustScore: int | None = None
    enabled: bool | Literal[0, 1] | None = None
    accessState: str | None = None
    lastSyncedAt: str | None = None
    lastSuccessAt: str | None = None
    lastAttemptAt: str | None = None
    nextRetryAt: str | None = None
    consecutiveFailures: int | None = None
    lastErrorCode: str | None = None
    lastFailureCode: str | None = None
    createdAt: str | None = None
    updatedAt: str | None = None


class TelegramChannelSaveResult(TransportModel):
    status: str
    saved: int
    channels: list[TelegramChannelItem]


class TelegramTaskStatus(TransportModel):
    jobId: str | None = None
    state: str
    stage: str | None = None
    createdAt: str | None = None
    updatedAt: str | None = None
    completedAt: str | None = None
    failureCode: str | None = None
    channelCount: int | None = None
    completedChannels: int | None = None
    processedCount: int | None = None
    resourceCount: int | None = None
    uniqueResourceCount: int | None = None
    duplicateCount: int | None = None
    channels: list[dict[str, Any]] | None = None
    originCount: int | None = None
    messageCount: int | None = None
    missingOrigins: int | None = None
    recoverableMessages: int | None = None
    processed: int | None = None
    recovered: int | None = None
    noCode: int | None = None
    corrected: int | None = None
    cleared: int | None = None
    review: int | None = None
    unavailable: int | None = None
    failed: int | None = None


class TelegramStatsResponse(TelegramAccountState):
    messageCount: int | None = None
    resourceCount: int | None = None
    syncQueueDepth: int | None = None
    lastSyncedAt: str | None = None


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


class ResourceCoverageGroup(TransportModel):
    season: int
    episodes: list[int]
    coverageKind: str


class ResourceOrigin(TransportModel):
    id: str
    provider: str
    sourceName: str | None = None
    sourceURL: str | None = None
    title: str
    publishedAt: str | None = None
    trustScore: int | float
    enabled: bool
    stale: bool
    accessCode: str | None = None
    accessCodeState: str | None = None
    accessCodeReviewRequired: bool | None = None
    shareURL: str
    transferUrl: str | None = None
    transferType: str | None = None
    transferLabel: str | None = None
    linkCheckApplicable: bool | None = None
    linkState: str | None = None
    linkCheckedAt: str | None = None
    messageCount: int | None = None
    coverageLabel: str | None = None
    coverageGroups: list[ResourceCoverageGroup] | None = None


class ResourceListItem(TransportModel):
    id: str
    title: str
    displayTitle: str | None = None
    displayName: str | None = None
    compactDisplayName: str | None = None
    coverageLabel: str | None = None
    coverageGroups: list[ResourceCoverageGroup] | None = None
    structuredKind: Literal["movie", "tv"] | None = None
    structuredYear: int | None = None
    shareURL: str
    shareURLWithAccess: str | None = None
    transferUrl: str | None = None
    transferType: str | None = None
    transferLabel: str | None = None
    linkCheckApplicable: bool | None = None
    accessCode: str | None = None
    providers: list[str]
    sourceCount: int
    linkState: str
    latestPublishedAt: str | None = None
    firstSeenAt: str | None = None
    lastSeenAt: str | None = None


class ResourceMediaBindingCoverage(TransportModel):
    season: int
    episode: int
    kind: str


class ResourceMediaBindingMedia(TransportModel):
    id: str
    tmdbId: int
    mediaKind: str
    title: str
    originalTitle: str | None = None
    releaseDate: str | None = None
    firstAirDate: str | None = None
    posterPath: str | None = None


class ResourceMediaBinding(TransportModel):
    id: str
    matchState: str
    confidence: int | float
    matchSource: str
    coverage: list[ResourceMediaBindingCoverage]
    media: ResourceMediaBindingMedia


class ResourceValidationEvent(TransportModel):
    id: str
    originId: str | None = None
    jobId: str | None = None
    kind: str
    resultCode: str | None = None
    previousState: str | None = None
    newState: str | None = None
    detail: str | None = None
    accessCode: str | None = None
    shareUrl: str | None = None
    createdAt: str


class ResourceDetailResponse(ResourceListItem):
    linkSummary: str | None = None
    linkCheckedAt: str | None = None
    linkExpiresAt: str | None = None
    classificationState: str | None = None
    permanentReason: str | None = None
    permanentVerifiedAt: str | None = None
    canCheck: bool
    canRecheckPermanent: bool
    origins: list[ResourceOrigin]
    mediaBindings: list[ResourceMediaBinding]
    validationEvents: list[ResourceValidationEvent]


class ResourcePage(TransportModel):
    items: list[ResourceListItem]
    nextCursor: str | None = None
    total: int | None = None


class VideoSizeJobSummary(TransportModel):
    jobId: str
    state: str


class VideoSizePublicationSummary(TransportModel):
    generation: str
    state: str
    relayConfirmedAt: str | None


class VideoSizeMaintenanceSummary(TransportModel):
    enabled: bool
    autoPublish: bool
    state: str
    coverageCount: int
    strmCount: int
    pendingCount: int
    observedAt: str | None
    earliestExpiresAt: str | None
    nextCheckAt: str | None
    lastError: str | None
    lastJob: VideoSizeJobSummary | None
    publication: VideoSizePublicationSummary | None


class ResourceStats(TransportModel):
    suspectedCount: int | None = None
    restoredCount: int | None = None
    transferTypeCounts: dict[str, int] | None = None
    states: dict[str, int] | None = None
    origins: dict[str, int] | None = None
    fetchQueueDepth: int | None = None
    latestResourceAt: str | None = None
    latestResourceProvider: str | None = None
    latestTelegramSyncAt: str | None = None
    resourceCount: int | None = None
    availableCount: int | None = None
    uncheckedCount: int | None = None
    notCheckableCount: int | None = None
    expiredCount: int | None = None
    permanentInvalidCount: int | None = None
    unknownCount: int | None = None


class ResourceMediaOption(TransportModel):
    id: str
    tmdbId: int
    mediaKind: str
    title: str
    originalTitle: str | None = None
    releaseDate: str | None = None
    firstAirDate: str | None = None
    posterPath: str | None = None


class ResourceCheckResponse(TransportModel):
    jobId: str | None = None
    state: str | None = None
    deduplicated: bool | None = None
    checked: int | None = None
    skippedResourceIds: list[str] = Field(default_factory=list)
    skippedTransferTypes: list[str] = Field(default_factory=list)


class ResourceBindResult(TransportModel):
    resourceId: str | None = None
    wokenTaskCount: int
    refreshedTaskCount: int


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


class DashboardRecentTask(TransportModel):
    id: str | None = None
    title: str | None = None
    season: int | None = None
    episode: int | None = None
    completedAt: str | None = None
    updatedAt: str | None = None
    state: str | None = None


class DashboardStats(TransportModel):
    subscriptions: int | None = None
    libraryItems: int | None = None
    activeTasks: int | None = None
    completedTasks: int | None = None
    failedTasks: int | None = None
    importedRecently: int | None = None
    importedPreviously: int | None = None


class DashboardNextRun(TransportModel):
    id: str
    at: str


class DashboardDrive(TransportModel):
    id: str
    name: str | None = None
    kind: str | None = None
    credentialConfigured: bool | None = None
    credentialValid: bool | None = None
    circuitState: str | None = None
    circuitUntil: str | None = None
    queueDepth: int | None = None
    lastRequestAt: str | None = None
    loginApp: str | None = None
    capabilities: Pan115Capabilities | None = None


class DashboardInventoryConnection(TransportModel):
    source: Literal["filesystem"] = "filesystem"
    rootId: str | None = None
    state: str | None = None
    reason: str | None = None


class DashboardResourceRefresh(TransportModel):
    lastCompletedAt: str | None = None
    queueDepth: int | None = None
    rateLimitedUntil: str | None = None


class DashboardPansouConnection(TransportModel):
    configured: bool | None = None
    healthy: bool | None = None
    authEnabled: bool | None = None
    channelCount: int | None = None
    pluginCount: int | None = None
    lastCheckedAt: str | None = None
    errorCode: str | None = None
    resourceRefresh: DashboardResourceRefresh | None = None


class DashboardTmdbConnection(TransportModel):
    configured: bool | None = None


class DashboardConnections(TransportModel):
    inventory: DashboardInventoryConnection | None = None
    drives: list[DashboardDrive] | None = None
    pan115: list[DashboardDrive] | None = None
    pansou: DashboardPansouConnection | None = None
    tmdb: DashboardTmdbConnection | None = None
    telegram: TelegramStatsResponse | None = None


class DashboardResponse(TransportModel):
    connections: DashboardConnections | None = None
    stats: DashboardStats | None = None
    nextRun: DashboardNextRun | None = None
    recentImported: list[DashboardRecentTask] | None = None
    recentFailed: list[DashboardRecentTask] | None = None
    resources: ResourceStats | None = None


# ---------------------------------------------------------------------------
# Library & Discovery
# ---------------------------------------------------------------------------


class LibraryItem(TransportModel):
    id: str
    serverId: str | None = None
    libraryId: str
    libraryName: str | None = None
    source: Literal["filesystem"] | None = None
    rootId: str | None = None
    assetId: str | None = None
    assetVersionId: str | None = None
    tmdbId: int | None = None
    title: str
    kind: str
    category: str | None = None
    posterURL: str | None = None
    overview: str | None = None
    productionYear: int | None = None
    runtimeMinutes: int | None = None
    path: str | None = None
    syncedAt: str
    status: str
    presentEpisodeCount: int
    expectedEpisodeCount: int
    expectedEpisodeCountKnown: bool
    missingEpisodeCount: int
    activeTaskCount: int
    subscriptionTracked: bool
    airingStatus: str | None = None
    latestEpisodeSeason: int | None = None
    latestEpisodeNumber: int | None = None
    latestEpisodeSource: Literal["tmdb", "filesystem"] | None = None


class LibraryPage(TransportModel):
    items: list[LibraryItem]
    nextCursor: str | None = None
    total: int | None = None


class LibraryOptionItem(TransportModel):
    libraryId: str
    libraryName: str
    itemCount: int


class LibraryEpisode(TransportModel):
    season: int
    episode: int
    title: str | None = None
    airDate: str | None = None
    aired: bool
    status: str
    taskId: str | None = None


class LibraryPrewarmState(TransportModel):
    status: str
    lastCompletedAt: str | None = None
    resultCount: int


class LibraryDetailResponse(LibraryItem):
    episodes: list[LibraryEpisode]
    prewarm: LibraryPrewarmState


class DiscoverySearchItem(TransportModel):
    id: int
    mediaType: str
    title: str
    originalTitle: str | None = None
    year: int | None = None
    posterPath: str | None = None
    posterURL: str | None = None
    releaseDate: str | None = None
    firstAirDate: str | None = None
    subscribed: bool
    subscriptionId: str | None = None
    inLibrary: bool | None = None
    kind: str | None = None
    tmdbId: int | None = None
    name: str | None = None
    posterUrl: str | None = None
    subscriptionTracked: bool | None = None


class DiscoverySeasonItem(TransportModel):
    season: int
    episodeCount: int
    name: str | None = None
    subscriptionId: str | None = None


class DiscoveryDetailResponse(TransportModel):
    id: int
    mediaType: str | None = None
    title: str | None = None
    originalTitle: str | None = None
    overview: str | None = None
    posterPath: str | None = None
    posterURL: str | None = None
    releaseDate: str | None = None
    status: str | None = None
    rating: int | float | None = None
    runtime: int | None = None
    genres: list[str] = Field(default_factory=list)
    seasons: list[DiscoverySeasonItem] | None = None
    subscribed: bool
    subscriptionId: str | None = None
    wholeSeriesSubscriptionId: str | None = None
    inLibrary: bool | None = None
    name: str | None = None
    tmdbId: int | None = None
    season: int | None = None
    firstAirDate: str | None = None


# ---------------------------------------------------------------------------
# Subscriptions extensions (mapping, siblings, pack scan)
# ---------------------------------------------------------------------------


class SubscriptionCreateResult(TransportModel):
    id: str
    title: str
    tmdbId: int
    kind: Literal["movie", "tv"]
    season: int | None = None
    enabled: bool | Literal[0, 1]
    createdAt: str | None = None
    archivedAt: str | None = None
    originalTitle: str | None = None
    aliases: str | None = None
    category: str | None = None
    quality: str | None = None
    resolution: str | None = None
    bestVersion: bool | Literal[0, 1] = False
    startEpisode: int | None = None
    posterPath: str | None = None
    posterURL: str | None = None
    releaseDate: str | None = None
    firstAirDate: str | None = None
    lastReconciledAt: str | None = None
    restored: bool
    jobId: str


class SubscriptionRestoreResult(TransportModel):
    status: str
    jobId: str | None = None


class TmdbSeasonShape(TransportModel):
    season: int
    episodeCount: int


class TmdbSibling(TransportModel):
    tmdbId: int
    title: str
    originalTitle: str | None = None
    firstAirDate: str | None = None
    marker: str
    state: Literal["blocked", "allowed", "duplicate"]
    source: str
    usedForDates: bool
    seasons: list[TmdbSeasonShape] | None = None
    seasonCount: int | None = None
    posterURL: str | None = None


class SeasonAlias(TransportModel):
    publisherSeason: int
    sourceTmdbId: int | None = None
    sourceTitle: str | None = None
    state: Literal["active", "pending", "rejected"]
    applied: bool
    reason: str | None = None
    basis: str | None = None
    sameAs: list[int] | None = None


class EpisodeMappingGroup(TransportModel):
    id: str
    name: str
    episodeCount: int


class EpisodeMappingSelf(TransportModel):
    tmdbId: int
    title: str
    seasons: list[TmdbSeasonShape]
    seasonCount: int | None = None
    groups: list[EpisodeMappingGroup] | None = None
    groupId: str | None = None
    groupChosenBy: Literal["auto", "user"] | None = None
    groupReason: str | None = None


class EpisodeMappingProbe(TransportModel):
    state: str | None = None
    jobId: str | None = None
    lastRunAt: str | None = None


class EpisodeMappingOverview(TransportModel):
    aliases: list[SeasonAlias]
    siblings: list[TmdbSibling]
    self: EpisodeMappingSelf | None = None
    pendingSeasons: list[int] | None = None
    probe: EpisodeMappingProbe


class EpisodeMappingRejectResult(TransportModel):
    rejectedCount: int


class TmdbSiblingsResponse(TransportModel):
    siblings: list[TmdbSibling]


class TmdbSiblingUpdateResult(TransportModel):
    sibling: TmdbSibling


class PackScanResumable(TransportModel):
    jobId: str
    state: str
    remainingCount: int
    url: str


class PackScanResumeResponse(TransportModel):
    scan: PackScanResumable | None = None


class PackFileOption(TransportModel):
    fileId: str
    name: str
    size: int
    path: str


class PackRow(TransportModel):
    taskId: str
    season: int
    episode: int
    title: str | None = None
    status: str
    fileId: str | None = None
    fileName: str | None = None
    path: str | None = None
    size: int
    note: str | None = None
    selected: bool
    options: list[PackFileOption]


class PackPreview(TransportModel):
    url: str
    subscriptionId: str
    rows: list[PackRow]
    wantedCount: int
    matchedCount: int
    seasonUnknownCount: int
    fileCount: int
    directoriesVisited: int
    truncated: str | None = None
    truncatedNote: str | None = None


class PackScanDetail(TransportModel):
    state: JobState
    progress: JobProgress | None = None
    detail: str | None = None
    error: Failure | None = None
    preview: PackPreview | None = None


class PackCommitResult(TransportModel):
    transferId: str
    targetDir: str
    episodeCount: int
    fileCount: int


# ---------------------------------------------------------------------------
# Tasks extensions (candidates & actions)
# ---------------------------------------------------------------------------


class TaskActionResult(TransportModel):
    id: str
    state: str
    jobId: str | None = None
    subscriptionId: str | None = None
    tmdbId: int | None = None
    mediaKind: str | None = None
    title: str | None = None
    season: int | None = None
    episode: int | None = None
    retryable: bool | None = None
    createdAt: str | None = None
    updatedAt: str | None = None
    completedAt: str | None = None
    nextRunAt: str | None = None
    failureStage: str | None = None
    failureCode: str | None = None
    failureDetail: str | None = None


class TaskCandidateSource(TransportModel):
    provider: str
    name: str
    sourceUrl: str | None = None
    publishedAt: str | None = None
    trustScore: int | float
    accessCode: str | None = None
    accessCodeConfigured: bool
    accessCodeState: str
    accessCodeReviewRequired: bool
    transferType: str
    transferLabel: str


class TaskCandidateItem(TransportModel):
    id: str
    taskId: str
    title: str
    url: str
    transferType: str
    transferLabel: str
    urlHash: str
    source: str
    titleMatched: bool
    seasonMatched: bool
    episodeMatched: bool
    highConfidence: bool
    publishedAt: str | None = None
    workTitle: str | None = None
    selected: bool
    createdAt: str
    resolution: str | None = None
    videoCodec: str | None = None
    dynamicRange: str | None = None
    qualityScore: int | float
    resourceId: str | None = None
    originId: str | None = None
    shareHash: str | None = None
    sources: list[TaskCandidateSource | str]
    matchReasons: list[str]
    autoExcluded: bool
    sourceCount: int
    coverageKind: str | None = None
    coveredEpisodeCount: int | None = None
    linkState: str | None = None
    linkSummary: str | None = None
    linkCheckedAt: str | None = None
    linkExpiresAt: str | None = None
    linkCacheHit: bool | None = None
    linkCheckApplicable: bool
    accessCodeConfigured: bool
    accessCode: str | None = None
    shareURL: str
    transferUrl: str
    displayName: str | None = None
    displayTitle: str | None = None
    coverageLabel: str | None = None
    structuredKind: str | None = None


class CandidateRefreshResult(TransportModel):
    task: TaskResponse
    candidateCount: int | None = None
    catalogMatchCount: int | None = None
    changed: bool | None = None
    candidates: list[TaskCandidateItem] | None = None


class CandidateCheckResult(TransportModel):
    checked: int
    skipped: int | None = None
    skippedTransferTypes: list[str] | None = None
    candidates: list[TaskCandidateItem]


# ---------------------------------------------------------------------------
# Message intake
# ---------------------------------------------------------------------------


class MessageFill(TransportModel):
    taskId: str
    season: int
    episode: int
    title: str | None = None


class MessageLinkMatch(TransportModel):
    subscriptionId: str
    title: str
    kind: str | None = None
    season: int
    titleAgrees: bool
    fills: list[MessageFill]


class MessageKnownResource(TransportModel):
    resourceId: str
    title: str
    firstSeenAt: str
    permanentState: str | None = None


class MessageLinkRow(TransportModel):
    url: str
    transferType: str
    transferLabel: str
    hasAccessCode: bool
    knownResource: MessageKnownResource | None = None
    structuredTitle: str | None = None
    season: int | None = None
    titleAgrees: bool
    matches: list[MessageLinkMatch]
    state: str


class MessagePreviewResponse(TransportModel):
    linkCount: int
    subscriptionCount: int
    rows: list[MessageLinkRow]


class MessageCommitScanJob(TransportModel):
    subscriptionId: str
    title: str
    jobId: str


class MessageCommitResponse(TransportModel):
    scanJobs: list[MessageCommitScanJob]
    attachedTaskCount: int


# ---------------------------------------------------------------------------
# Temp import
# ---------------------------------------------------------------------------


class TempImportDirectories(TransportModel):
    done: int
    total: int


class TempImportRunView(TransportModel):
    runId: str | None = None
    state: str | None = None
    stage: str | None = None
    phase: str | None = None
    error: str | None = None
    directories: TempImportDirectories | None = None
    videos: int | None = None
    sidecars: int | None = None
    counts: dict[str, int] | None = None


class TempImportCandidate(TransportModel):
    id: int
    title: str
    year: int | None = None
    kind: Literal["tv", "movie"]
    exact: bool | None = None


class TempImportSelection(TransportModel):
    tmdbId: int
    kind: str
    category: str
    title: str
    releaseDate: str | None = None
    targetSeason: int | None = None
    episodeOffset: int | None = None
    matchSource: str | None = None


class TempImportGroup(TransportModel):
    groupId: str
    folder: str
    query: str
    status: str
    reason: str | None = None
    fileCount: int
    revision: int
    candidates: list[TempImportCandidate]
    selection: TempImportSelection | None = None
    jobId: str | None = None


class TempImportGroupPage(TransportModel):
    total: int
    offset: int
    limit: int | None = None
    items: list[TempImportGroup]


class TempImportFileSource(TransportModel):
    name: str
    path: str
    size: int


class TempImportSameEpisode(TransportModel):
    path: str
    name: str
    size: int


class TempImportFileResult(TransportModel):
    status: str | None = None
    actualPath: str | None = None
    error: str | None = None
    strmDone: bool | None = None


class TempImportFileItem(TransportModel):
    fileId: str
    source: TempImportFileSource
    status: str
    error: str | None = None
    season: int | None = None
    episode: int | None = None
    target: str | None = None
    sameEpisode: list[TempImportSameEpisode]
    recycle: list[str]
    result: TempImportFileResult | None = None


class TempImportGroupDetail(TempImportGroup):
    files: list[TempImportFileItem]


class TempImportConflictFile(TransportModel):
    fileId: str
    source: TempImportFileSource
    target: str | None = None
    sameEpisode: list[TempImportSameEpisode]
    toRecycle: list[str]


class TempImportConflict(TransportModel):
    selection: TempImportSelection
    mismatch: bool
    recycle: bool
    files: list[TempImportConflictFile]


class TempImportGroupImportResult(TransportModel):
    requiresConfirmation: bool | None = None
    token: str | None = None
    conflict: TempImportConflict | None = None
    jobId: str | None = None
    state: str | None = None
    deduplicated: bool | None = None


class TempImportGroupRetryResult(TransportModel):
    groupId: str
    status: str


class TempImportSourcesResponse(TransportModel):
    root: str
    folders: list[str]
    rootFiles: int


# ---------------------------------------------------------------------------
# Operations, Notifications, System STRM orphans
# ---------------------------------------------------------------------------


class OperationRun(TransportModel):
    jobId: str
    state: str
    source: str
    completedAt: str | None = None


class OperationDetail(TransportModel):
    queueDepth: int | None = None
    rateLimitedUntil: str | None = None


class OperationItem(TransportModel):
    id: str
    group: str
    schedulable: bool
    danger: bool
    requires: str | None = None
    cron: str | None = None
    enabled: bool | Literal[0, 1] | None = None
    nextRunAt: str | None = None
    available: bool
    unavailableReason: str | None = None
    active: OperationRun | None = None
    lastRun: OperationRun | None = None
    detail: OperationDetail | None = None


class OperationListResponse(TransportModel):
    items: list[OperationItem]


class ScheduleUpdateResult(TransportModel):
    status: str
    nextRunAt: str | None = None


class NotificationItem(TransportModel):
    id: str
    title: str
    functionLabel: str | None = None
    updatedAt: str | None = None
    unread: bool | None = None
    error: Failure | None = None


class NotificationCondition(TransportModel):
    id: str
    tone: str | None = None
    message: str
    href: str | None = None


class NotificationsResponse(TransportModel):
    unread: int = 0
    items: list[NotificationItem] = Field(default_factory=list)
    conditions: list[NotificationCondition] = Field(default_factory=list)


class NotificationAckResult(TransportModel):
    unread: int
    readBefore: str | None = None


class StrmOrphanItem(TransportModel):
    path: str
    cloudPath: str
    reason: str
    detectedAt: str


class StrmOrphanListResponse(TransportModel):
    items: list[StrmOrphanItem]


class StrmOrphanDeleteResponse(TransportModel):
    deleted: int
    rejected: list[str]

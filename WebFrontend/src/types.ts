import type { components } from "./generated/api";

export type SystemUpdateStatus = components["schemas"]["SystemUpdateView"];
export type UpdateRequestReceipt = components["schemas"]["UpdateRequestReceipt"];
export type UpdateAccepted = components["schemas"]["UpdateAccepted"];

export type JobState = components["schemas"]["JobSummary"]["state"];
export type JobSummary = components["schemas"]["JobSummary"];
export type JobEvent = components["schemas"]["JobEvent"];
export type JobRelation = components["schemas"]["JobRelation"];
export type JobDetail = components["schemas"]["JobDetail"];
export type JobCounts = components["schemas"]["JobCounts"];
export type JobQueueBucket = components["schemas"]["JobQueueBucket"];
export type JobSummaryResponse = components["schemas"]["JobSummaryResponse"];

export type SubscriptionListItem = components["schemas"]["SubscriptionListItem"];
export type SubscriptionEpisode = components["schemas"]["SubscriptionEpisode"];
export type SubscriptionDetail = components["schemas"]["SubscriptionDetail"];
export type SubscriptionCreateResult = components["schemas"]["SubscriptionCreateResult"];

export type TmdbSeasonShape = components["schemas"]["TmdbSeasonShape"];
export type TmdbSibling = components["schemas"]["TmdbSibling"];
export type SeasonAlias = components["schemas"]["SeasonAlias"];
export type EpisodeMappingOverview = components["schemas"]["EpisodeMappingOverview"];

export type DashboardResponse = components["schemas"]["DashboardResponse"];
export type DashboardDrive = components["schemas"]["DashboardDrive"];

export interface SystemStatus {
  components?: Record<string, {
    ready?: boolean;
    disabled?: boolean;
    lastError?: string | null;
  }>;
}

export type AsyncJobResponse = components["schemas"]["AsyncJobAccepted"];

export interface CursorPage<T> {
  items: T[];
  nextCursor?: string | null;
  total?: number;
}

export type ResourceCoverageGroup = components["schemas"]["ResourceCoverageGroup"];
export type ResourceOrigin = components["schemas"]["ResourceOrigin"];
export type ResourceListItem = components["schemas"]["ResourceListItem"];
export type ResourceMediaBindingCoverage = components["schemas"]["ResourceMediaBindingCoverage"];
export type ResourceMediaBindingMedia = components["schemas"]["ResourceMediaBindingMedia"];
export type ResourceMediaBinding = components["schemas"]["ResourceMediaBinding"];
export type ResourceValidationEvent = components["schemas"]["ResourceValidationEvent"];
export type ResourceDetail = components["schemas"]["ResourceDetailResponse"];
export type ResourcePage = components["schemas"]["ResourcePage"];
export type ResourceStats = components["schemas"]["ResourceStats"];
export type ResourceMediaOption = components["schemas"]["ResourceMediaOption"];
export type ResourceCheckResponse = components["schemas"]["ResourceCheckResponse"];

export type Settings = components["schemas"]["SettingsResponse"];
export type SettingsSaveResult = components["schemas"]["SettingsSaveResult"];
export type ServiceTestResult = components["schemas"]["ServiceTestResult"];
export type PansouTestResult = components["schemas"]["PansouTestResult"];
export type PlayerSubscriptionSettings = components["schemas"]["PlayerSubscriptionSettingsResponse"];

export type Pan115Capabilities = components["schemas"]["Pan115Capabilities"];
export type Drive = components["schemas"]["DriveItem"];
export type DriveTestResult = components["schemas"]["DriveTestResult"];
export type DriveTransferTestResult = components["schemas"]["DriveTransferTestResult"];
export type Pan115RiskItem = components["schemas"]["Pan115RiskItem"];
export type Pan115FolderPage = components["schemas"]["Pan115FolderPage"];
export type Pan115QrToken = components["schemas"]["Pan115QrToken"];
export type Pan115QrStatus = components["schemas"]["Pan115QrStatus"];
export type Pan115QrCookieResult = components["schemas"]["Pan115QrCookieResult"];

export type TelegramAccountState = components["schemas"]["TelegramAccountState"];
export type TelegramChannelPreview = components["schemas"]["TelegramChannelPreview"];
export type TelegramChannelItem = components["schemas"]["TelegramChannelItem"];
export type TelegramTaskStatus = components["schemas"]["TelegramTaskStatus"];
export type TelegramStatsResponse = components["schemas"]["TelegramStatsResponse"];

export type LibraryItem = components["schemas"]["LibraryItem"];
export type LibraryPage = components["schemas"]["LibraryPage"];
export type LibraryOption = components["schemas"]["LibraryOptionItem"];
export type LibraryEpisode = components["schemas"]["LibraryEpisode"];
export type LibraryPrewarmState = components["schemas"]["LibraryPrewarmState"];
export type LibraryDetail = components["schemas"]["LibraryDetailResponse"];

export type DiscoverySearchItem = components["schemas"]["DiscoverySearchItem"];
export type DiscoveryDetail = components["schemas"]["DiscoveryDetailResponse"];

export type TaskCandidateSource = components["schemas"]["TaskCandidateSource"];
export type TaskCandidate = components["schemas"]["TaskCandidateItem"];
export type CandidateCheckResult = components["schemas"]["CandidateCheckResult"];

export type OperationRun = components["schemas"]["OperationRun"];
export type OperationItem = components["schemas"]["OperationItem"];
export type OperationListResponse = components["schemas"]["OperationListResponse"];

export type NotificationItem = components["schemas"]["NotificationItem"];
export type NotificationCondition = components["schemas"]["NotificationCondition"];
export type NotificationsResponse = components["schemas"]["NotificationsResponse"];

export type StrmOrphanItem = components["schemas"]["StrmOrphanItem"];
export type StrmOrphanListResponse = components["schemas"]["StrmOrphanListResponse"];
export type StrmOrphanDeleteResponse = components["schemas"]["StrmOrphanDeleteResponse"];

export type PackRow = components["schemas"]["PackRow"];
export type PackScanResumable = components["schemas"]["PackScanResumable"];
export type PackPreview = components["schemas"]["PackPreview"];
export type PackScanDetail = components["schemas"]["PackScanDetail"];
export type PackCommitResult = components["schemas"]["PackCommitResult"];

export type MessageFill = components["schemas"]["MessageFill"];
export type MessageLinkMatch = components["schemas"]["MessageLinkMatch"];
export type MessageKnownResource = components["schemas"]["MessageKnownResource"];
export type MessageLinkRow = components["schemas"]["MessageLinkRow"];
export type MessagePreviewResponse = components["schemas"]["MessagePreviewResponse"];
export type MessageCommitResponse = components["schemas"]["MessageCommitResponse"];

export type TempImportCandidate = components["schemas"]["TempImportCandidate"];
export type TempImportRunView = components["schemas"]["TempImportRunView"];
export type TempImportGroup = components["schemas"]["TempImportGroup"];
export type TempImportFileItem = components["schemas"]["TempImportFileItem"];
export type TempImportGroupDetail = components["schemas"]["TempImportGroupDetail"];
export type TempImportConflict = components["schemas"]["TempImportConflict"];
export type TempImportGroupPage = components["schemas"]["TempImportGroupPage"];

/** Canonical inventory transport models generated from the live route contracts. */
export type InventoryOverview = components["schemas"]["InventoryOverview"];
export type InventoryRoot = components["schemas"]["InventoryRoot"];
export type InventoryScan = components["schemas"]["InventoryScan"];
export type InventoryAsset = components["schemas"]["InventoryAsset"];
export type InventoryAssetPage = components["schemas"]["InventoryAssetPage"];
export type InventoryVersion = components["schemas"]["InventoryVersion"];
export type AssetObservation = components["schemas"]["AssetObservationResponse"];
export type AssetProvenance = components["schemas"]["AssetProvenance"];

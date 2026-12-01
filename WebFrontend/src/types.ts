import type { components } from "./generated/api";

export type SystemUpdateStatus = components["schemas"]["SystemUpdateView"];
export type UpdateRequestReceipt = components["schemas"]["UpdateRequestReceipt"];
export type UpdateAccepted = components["schemas"]["UpdateAccepted"];
export type EpisodeResolutionPage = components["schemas"]["EpisodeResolutionPage"];
export type EpisodeSourceResolution = components["schemas"]["EpisodeSourceResolution"];
export type EpisodeResolutionCommand = components["schemas"]["EpisodeResolutionCommand"];
export type EpisodeResolutionAccepted = components["schemas"]["EpisodeResolutionAccepted"];
export type NumberingChoice = components["schemas"]["NumberingChoice"];
export type NumberingOption = components["schemas"]["NumberingOption"];
export type EpisodeWorkView = components["schemas"]["EpisodeWorkView"];
export type NativeEpisodePage = components["schemas"]["NativeEpisodePage"];
export type NativeEpisodeItem = components["schemas"]["NativeEpisodeItem"];
export type AssociationCommand = components["schemas"]["AssociationCommand"];
export type AssociationAccepted = components["schemas"]["AssociationAccepted"];

export type JobSummary = components["schemas"]["JobSummary"];
export type JobDetail = components["schemas"]["JobDetail"];
export type JobCounts = components["schemas"]["JobCounts"];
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

export type SystemStatus = components["schemas"]["SystemStatus"];
export type SessionStatus = components["schemas"]["SessionStatus"];
export type LoginResult = components["schemas"]["LoginResult"];
export type LogPage = components["schemas"]["LogPage"];

export type AsyncJobResponse = components["schemas"]["AsyncJobAccepted"];

export interface CursorPage<T> {
  items: T[];
  nextCursor?: string | null;
  total?: number;
}

export type ResourceOrigin = components["schemas"]["ResourceOrigin"];
export type ResourceListItem = components["schemas"]["ResourceListItem"];
export type ResourceDetail = components["schemas"]["ResourceDetailResponse"];
export type ResourceStats = components["schemas"]["ResourceStats"];
export type ResourceMediaOption = components["schemas"]["ResourceMediaOption"];

export type Settings = components["schemas"]["SettingsResponse"];
export type SettingsSaveResult = components["schemas"]["SettingsSaveResult"];
export type PlayerSubscriptionSettings = components["schemas"]["PlayerSubscriptionSettingsResponse"];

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

export type LibraryItem = components["schemas"]["LibraryItem"];
export type LibraryPage = components["schemas"]["LibraryPage"];
export type LibraryOption = components["schemas"]["LibraryOptionItem"];
export type LibraryDetail = components["schemas"]["LibraryDetailResponse"];

export type DiscoverySearchItem = components["schemas"]["DiscoverySearchItem"];
export type DiscoveryDetail = components["schemas"]["DiscoveryDetailResponse"];

export type TaskCandidate = components["schemas"]["TaskCandidateItem"];

export type OperationItem = components["schemas"]["OperationItem"];

export type NotificationItem = components["schemas"]["NotificationItem"];
export type NotificationsResponse = components["schemas"]["NotificationsResponse"];

export type StrmOrphanListResponse = components["schemas"]["StrmOrphanListResponse"];
export type StrmOrphanDeleteResponse = components["schemas"]["StrmOrphanDeleteResponse"];

export type PackRow = components["schemas"]["PackRow"];
export type PackScanResumable = components["schemas"]["PackScanResumable"];
export type PackScanDetail = components["schemas"]["PackScanDetail"];

export type MessageLinkMatch = components["schemas"]["MessageLinkMatch"];
export type MessageLinkRow = components["schemas"]["MessageLinkRow"];
export type MessagePreviewResponse = components["schemas"]["MessagePreviewResponse"];
export type MessageCommitResponse = components["schemas"]["MessageCommitResponse"];

export type TempImportRunView = components["schemas"]["TempImportRunView"];
export type TempImportGroupDetail = components["schemas"]["TempImportGroupDetail"];
export type TempImportConflict = components["schemas"]["TempImportConflict"];
export type TempImportGroupPage = components["schemas"]["TempImportGroupPage"];

/** Canonical inventory transport models generated from the live route contracts. */
export type InventoryOverview = components["schemas"]["InventoryOverview"];
export type InventoryScan = components["schemas"]["InventoryScan"];
export type InventoryAssetPage = components["schemas"]["InventoryAssetPage"];
export type InventoryVersion = components["schemas"]["InventoryVersion"];
export type AssetObservation = components["schemas"]["AssetObservationResponse"];
export type AssetProvenance = components["schemas"]["AssetProvenance"];

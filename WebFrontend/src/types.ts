export type JobState =
  | "queued"
  | "running"
  | "waiting_user"
  // 等着资源入库，不是等着人。见 job_center/constants.py 的 PIPELINE_STATE_SQL。
  | "waiting_resource"
  | "waiting_retry"
  | "succeeded"
  // Media pipeline rows keep their own vocabulary through the job read model.
  | "completed"
  | "adopted"
  | "failed"
  | "cancelled";

export type JobFunction =
  | "search"
  | "transfer"
  | "organize"
  | "strm"
  | "emby"
  | "sync"
  | "system";

export interface JobSummary {
  id: string;
  module: "media" | "resources" | "sync" | "system";
  function?: JobFunction;
  functionLabel?: string;
  kind: string;
  title: string;
  source: string;
  state: JobState;
  stage?: string;
  progress?: {
    type: "none" | "count" | "steps" | "indeterminate";
    current: number;
    total?: number;
    percent?: number;
    unit?: string;
  };
  updatedAt: string;
  canRetry: boolean;
  canCancel: boolean;
  error?: { code?: string; message?: string };
  subscriptionId?: string;
  season?: number;
  episode?: number;
  domainTaskId?: string;
  transferState?: string;
  providerState?: string;
  providerCode?: string | null;
  providerReceiveId?: string | null;
  providerProgress?: number | null;
  providerMessage?: string | null;
  targetDir?: string;
  elapsedSeconds?: number | null;
  nextCheckAt?: string | null;
  lastReceiveCheckedAt?: string | null;
  receiveCheckCount?: number;
  unconfirmedChecks?: number;
  sharedTransfer?: boolean;
  relatedEpisodeCount?: number;
  canResubmit?: boolean;
  shareUrl?: string | null;
  transferUrl?: string | null;
  accessCode?: string | null;
  accessCodeState?: "configured" | "missing" | "needs_review" | "source_unavailable" | string;
  accessCodeReviewRequired?: boolean;
  resourceId?: string | null;
  transferType?: "share" | "ed2k" | "magnet" | string;
  transferLabel?: string;
}

/**
 * 一条订阅在列表里的样子。后端 /api/v1/subscriptions 把 subscription 表整行
 * to_camel 之后再补四个算出来的字段，所以这里是「表里的列 + 四个统计」，不是
 * 详情页那份（详情另带 tasks / episodes）。
 */
export interface SubscriptionListItem {
  id: string;
  title: string;
  tmdbId: number;
  kind: "movie" | "tv";
  season?: number | null;
  enabled: boolean;
  createdAt: string;
  archivedAt?: string | null;
  originalTitle?: string | null;
  aliases?: string | null;
  category?: string | null;
  quality?: string | null;
  resolution?: string | null;
  bestVersion?: boolean;
  startEpisode?: number | null;
  posterPath?: string | null;
  posterURL?: string | null;
  releaseDate?: string | null;
  firstAirDate?: string | null;
  lastReconciledAt?: string | null;
  // library_status 的取值，见 app/domain.py。
  status?: "not_in_library" | "partial" | "complete" | "ended" | "current_complete" | string;
  taskCount: number;
  activeTaskCount: number;
}

export interface AsyncJobResponse {
  jobId: string;
  state?: string;
  deduplicated?: boolean;
}

export interface CursorPage<T> {
  items: T[];
  nextCursor?: string | null;
  total?: number;
}

export interface ResourceCoverageGroup {
  season: number;
  episodes: number[];
  coverageKind: "episode" | "season_pack" | "season";
}

export interface ResourceOrigin {
  id: string;
  provider: string;
  sourceName?: string | null;
  sourceURL?: string | null;
  title: string;
  publishedAt?: string | null;
  trustScore: number;
  enabled: boolean;
  stale: boolean;
  accessCode?: string | null;
  accessCodeState?: string;
  accessCodeReviewRequired?: boolean;
  shareURL: string;
  transferUrl?: string;
  transferType?: "share" | "ed2k" | "magnet" | string;
  transferLabel?: string;
  linkCheckApplicable?: boolean;
  linkState?: string | null;
  linkCheckedAt?: string | null;
  messageCount?: number;
  coverageLabel?: string;
  coverageGroups?: ResourceCoverageGroup[];
}

export interface ResourceListItem {
  id: string;
  title: string;
  displayTitle?: string;
  displayName?: string;
  compactDisplayName?: string;
  coverageLabel?: string;
  coverageGroups?: ResourceCoverageGroup[];
  structuredKind?: "movie" | "tv" | null;
  structuredYear?: number | null;
  shareURL: string;
  shareURLWithAccess?: string;
  transferUrl?: string;
  transferType?: "share" | "ed2k" | "magnet" | string;
  transferLabel?: string;
  linkCheckApplicable?: boolean;
  accessCode?: string | null;
  providers: string[];
  sourceCount: number;
  linkState: string;
  latestPublishedAt?: string | null;
  firstSeenAt?: string | null;
  lastSeenAt?: string | null;
}

export interface ResourceDetail extends ResourceListItem {
  linkSummary?: string | null;
  linkCheckedAt?: string | null;
  linkExpiresAt?: string | null;
  classificationState?: string;
  permanentReason?: string | null;
  permanentVerifiedAt?: string | null;
  canCheck: boolean;
  canRecheckPermanent: boolean;
  origins: ResourceOrigin[];
  mediaBindings: Array<Record<string, any>>;
  validationEvents: Array<Record<string, any>>;
}

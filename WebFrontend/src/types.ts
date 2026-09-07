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

/** 一集在页面上的样子：TMDB 说它存在，加上流程任务给它的当前状态。 */
export interface SubscriptionEpisode {
  season: number;
  episode: number;
  title?: string | null;
  airDate?: string | null;
  aired: boolean;
  /** 没有任务时是 completed / not_in_library / not_aired，有任务时就是任务状态。 */
  status: string;
  taskId?: string | null;
  pipelineState?: string | null;
  function?: string | null;
  functionLabel?: string | null;
  failureStage?: string | null;
  retryable: boolean;
  canRetry: boolean;
  canCancel: boolean;
  canSelectCandidate: boolean;
  canResearch: boolean;
  /** 转存回来一个文件也对不上时，由人指认包里的哪个文件是这一集。 */
  canConfirmFile: boolean;
  failure?: { code?: string | null; message?: string | null } | null;
}

export interface SeasonAliasMatch {
  title?: string | null;
  publisherEpisode: number;
  tmdbSeason: number;
  tmdbEpisode: number;
  publishedAt: string;
  airDate: string;
  days: number;
}

/** 一截发布组集号落在 TMDB 的哪里。发布组把整部剧当第一季时，一季会有好几段。 */
export interface SeasonAliasSegment {
  publisherFrom: number;
  /** 不封顶的分段没有终点：集号一路往上都算数。 */
  publisherTo?: number | null;
  tmdbSeason: number;
  tmdbEpisodeFrom: number;
  episodeSpan?: number | null;
}

/** TMDB 上同一部剧的另一个条目：重剪版、年番、续作，或者干脆是条重复。 */
/** 一个 TMDB 条目的季集结构：共几季、每季多少集。 */
export interface TmdbSeasonShape {
  season: number;
  episodeCount: number;
}

export interface TmdbSibling {
  tmdbId: number;
  title: string;
  originalTitle?: string | null;
  firstAirDate?: string | null;
  marker: string;
  /** blocked：默认不绑。allowed：人放行了。duplicate：同名重复条目，不参与拦截。 */
  state: "blocked" | "allowed" | "duplicate";
  source: string;
  usedForDates: boolean;
  /** v67 之前存下的条目没有这两列，下一次探测才补得上，所以都可能是空的。 */
  seasons?: TmdbSeasonShape[];
  seasonCount?: number | null;
  posterURL?: string | null;
}

export interface SeasonAlias {
  publisherSeason: number;
  /** 这条对照是按哪个同族条目的播出日期算出来的；落点仍在订阅自己的号里。 */
  sourceTmdbId?: number | null;
  sourceTitle?: string | null;
  segments: SeasonAliasSegment[];
  state: "active" | "pending" | "rejected";
  applied: boolean;
  source: string;
  summary: string;
  reason?: string | null;
  basis?: string | null;
  matches: SeasonAliasMatch[];
  alternatives: Array<{ label: string; best?: number | null }>;
}

/**
 * 剧集映射的整个读模型：一次请求给全。
 *
 * 对照和同族名单是同一件事的两半——``sourceTmdbId`` 就是「这条映射由哪个 TMDB
 * 条目算出来」，界面按条目分组摆。分两个请求还有个更实际的毛病：探测跑起来时要
 * 轮询，两个 query 各自轮询会互相打架。
 */
export interface EpisodeMappingOverview {
  aliases: SeasonAlias[];
  siblings: TmdbSibling[];
  /** 本订阅自己的季集结构，摆在同族那几行旁边好比对。海报走 detail 那一份。 */
  self?: {
    tmdbId: number;
    title: string;
    seasons: TmdbSeasonShape[];
    seasonCount?: number | null;
  };
  /** 资源声称、而这部剧现在翻不动的发布组季号。非空就该请人进来指一个条目。 */
  pendingSeasons?: number[];
  /** 上一次探测的下落。``lastRunAt`` 只认成功的那一次，失败不算「探过了」。 */
  probe: {
    state?: string | null;
    jobId?: string | null;
    lastRunAt?: string | null;
  };
}

export interface TransferFile {
  fileId: string;
  name: string;
  size: number;
}

export interface SubscriptionDetail extends SubscriptionListItem {
  episodes: SubscriptionEpisode[];
  tasks: Array<Record<string, unknown>>;
  prewarm?: Record<string, unknown> | null;
  /** subscription_resource_refresh 那一行；从没刷新过时后端给的是空对象。 */
  resourceRefresh?: {
    lastEvaluatedAt?: string | null;
    lastStartedAt?: string | null;
    lastCompletedAt?: string | null;
    lastResult?: string | null;
    lastSkipReason?: string | null;
    nextEligibleAt?: string | null;
    lastJobId?: string | null;
    lastErrorCode?: string | null;
  } | null;
}

/** /api/v1/jobs/summary 的读模型：按 module 和按功能各聚合一份。 */
export interface JobCounts {
  queued: number;
  running: number;
  waitingUser: number;
  waitingResource: number;
  waitingRetry: number;
  failed: number;
  succeeded: number;
  cancelled: number;
}

export interface JobSummaryResponse {
  modules?: Partial<Record<"media" | "resources" | "sync" | "system", Partial<JobCounts>>>;
  functions?: Record<string, Partial<JobCounts>>;
  attentionCount?: number;
  clearableCount?: number;
  clearableFailedCount?: number;
}

/** 首页读模型。后端比前端新一个版本时，多出来的字段这里看不见也不会坏。 */
export interface DashboardResponse {
  stats?: {
    subscriptions?: number;
    libraryItems?: number;
    activeTasks?: number;
    completedTasks?: number;
    failedTasks?: number;
    importedRecently?: number;
    importedPreviously?: number;
  };
  /** 启用中的定时计划里最早的那一条；一条都没启用时是 null。 */
  nextRun?: { id: string; at: string } | null;
  resources?: {
    resourceCount?: number;
    availableCount?: number;
    uncheckedCount?: number;
    notCheckableCount?: number;
  };
  connections?: {
    pansou?: {
      configured?: boolean;
      resourceRefresh?: {
        lastCompletedAt?: string | null;
        queueDepth?: number;
        rateLimitedUntil?: string | null;
      };
    };
    // drives 是新名字，pan115 是旧的；后端两个都可能给。
    drives?: DashboardDrive[];
    pan115?: DashboardDrive[];
  };
}

export interface DashboardDrive {
  id: string;
  name?: string | null;
  kind?: string | null;
  credentialConfigured?: boolean;
  credentialValid?: boolean | null;
  circuitState?: string;
  queueDepth?: number;
}

export interface SystemStatus {
  components?: Record<string, {
    ready?: boolean;
    disabled?: boolean;
    lastError?: string | null;
  }>;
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

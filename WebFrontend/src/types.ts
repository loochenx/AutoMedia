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
  createdAt: string;
  startedAt?: string | null;
  updatedAt: string;
  completedAt?: string | null;
  nextRunAt?: string | null;
  canRetry: boolean;
  canCancel: boolean;
  cancelRequested: boolean;
  error?: { code?: string; message?: string };
  subscriptionId?: string;
  season?: number;
  episode?: number;
  domainTaskId?: string;
  pipelineState?: string | null;
  canSelectCandidate?: boolean;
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
 * 任务详情页的时间线：系统作业事件与媒体流程事件共用一套字段，各自只填自己
 * 有的那部分（见 job_center/read_model.py 的 _event_item / _media_detail）。
 */
export interface JobEvent {
  id: string;
  stage?: string | null;
  fromState?: string | null;
  toState?: string | null;
  detail?: string | null;
  progressCurrent?: number | null;
  progressTotal?: number | null;
  shareUrl?: string | null;
  accessCode?: string | null;
  resourceId?: string | null;
  shareHash?: string | null;
  createdAt: string;
}

/** 任务详情页的子任务/关联任务一行：只够列出来跳转，不带各自的完整状态。 */
export interface JobRelation {
  type: string;
  id: string;
  title: string;
  relation: string;
}

export interface JobDetail extends JobSummary {
  events: JobEvent[];
  children: JobRelation[];
  relatedTasks: JobRelation[];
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
  /** 这一集在资源里写成什么样。一集可以落在好几条对照里，也可以一条都没有。 */
  aliases?: { season: number; episode: number }[];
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

/**
 * 一条对照在界面上剩下的全部内容：**它是谁算的、现在算不算数。**
 *
 * 「第 2 季 → TMDB 第 1 季第 53 集起（54 集）」那种落点是词典的内部结构，映射完
 * 才产生，供翻译时查。界面上一行是一个 TMDB 条目——一个状态、一次点击。
 */
export interface SeasonAlias {
  publisherSeason: number;
  /** 这条对照是按哪个同族条目的播出日期算出来的；落点仍在订阅自己的号里。 */
  sourceTmdbId?: number | null;
  sourceTitle?: string | null;
  state: "active" | "pending" | "rejected";
  applied: boolean;
  /** 没生效时的那句「为什么」。生效了的行不带它。 */
  reason?: string | null;
  /** 这条别名是怎么来的：剧集组或者哪种后备规律。只有本订阅名下（sourceTmdbId
   *  为空）的行才有，例如「TMDB 剧集组「分季（Seasons）」」「季标签只是装饰」。 */
  basis?: string | null;
  /** 本订阅名下这条别名，和哪些同族条目（TMDB ID）算出来的落点完全一致——
   *  那些条目不用再占一条自己的别名，界面上显示「与本订阅一致」就够了。 */
  sameAs?: number[];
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
    /** 本订阅在 TMDB 上的非空剧集组；探测过才有，没探过是 undefined。 */
    groups?: { id: string; name: string; episodeCount: number }[];
    /** 当前生效的剧集组；空表示没用剧集组，后备规律接管。 */
    groupId?: string | null;
    groupChosenBy?: "auto" | "user" | null;
    /** 一句完整的话：为什么是这个组，或者为什么不用组。 */
    groupReason?: string | null;
  };
  /** 资源里写着、而这部剧现在翻不动的那些季号。非空就该请人进来指一个条目。 */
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

/** 一个功能队列此刻的排队情况，见 job_center/read_model.py 的 queue_summary()。 */
export interface JobQueueBucket {
  queued: number;
  running: number;
  oldestWaitSeconds: number;
}

export interface JobSummaryResponse {
  modules?: Partial<Record<"media" | "resources" | "sync" | "system", Partial<JobCounts>>>;
  functions?: Record<string, Partial<JobCounts>>;
  queue?: Record<string, JobQueueBucket>;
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

/** 一条媒体归类命中的季集范围，见 resource_catalog.py 的 _binding_public()。 */
export interface ResourceMediaBindingCoverage {
  season: number;
  episode: number;
  kind: string;
}

/** 归类绑定指向的媒体，字段来自 catalog_media，见 resource_catalog.py 的 _media_public()。 */
export interface ResourceMediaBindingMedia {
  id: string;
  tmdbId: number;
  mediaKind: string;
  title: string;
  originalTitle?: string | null;
  releaseDate?: string | null;
  firstAirDate?: string | null;
  posterPath?: string | null;
}

export interface ResourceMediaBinding {
  id: string;
  matchState: string;
  confidence: number;
  matchSource: string;
  coverage: ResourceMediaBindingCoverage[];
  media: ResourceMediaBindingMedia;
}

/** 资源详情页的验证时间线，见 resource_catalog.py 的 resource_get()。 */
export interface ResourceValidationEvent {
  id: string;
  originId?: string | null;
  jobId?: string | null;
  kind: string;
  resultCode?: string | null;
  previousState?: string | null;
  newState?: string | null;
  detail?: string | null;
  accessCode?: string | null;
  shareUrl?: string | null;
  createdAt: string;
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
  mediaBindings: ResourceMediaBinding[];
  validationEvents: ResourceValidationEvent[];
}

/**
 * GET /api/v1/settings 的整份读模型，见 app/routes/settings.py 的 settings()。
 * jobRetentionDays / taskEventRetentionDays / logBufferSize 三个字段 AppConfig
 * 里其实有，但这条路由手写返回体时没有带上——按「后端确实可能缺省」处理，标成可选。
 */
export interface Settings {
  tmdbAPIKeyConfigured: boolean;
  redirectBaseURL: string;
  embyBaseURL: string;
  tmdbAPIBaseURL: string;
  tmdbAPIBaseURLChoices: string[];
  tmdbUseProxy: boolean;
  pansouAPIAddress: string;
  pansouTokenConfigured: boolean;
  monitoredTgChannels: string;
  strReplaceRules: Array<Record<string, unknown>>;
  httpProxy: string;
  tempDir: string;
  targetDir: string;
  localMediaRoot: string;
  scrapeMode: string;
  enableTgNotify: boolean;
  enableTgIntake: boolean;
  tgBotTokenConfigured: boolean;
  tgChatId: string;
  telegramUserAPIConfigured: boolean;
  resourcePrewarmScope: string;
  organizeDedupeRule: string;
  jobRetentionDays?: number;
  taskEventRetentionDays?: number;
  logBufferSize?: number;
}

/** POST/PATCH /api/v1/settings 的返回体，见 app/routes/settings.py 的 _save()。 */
export interface SettingsSaveResult {
  status: "ok" | "warning";
  message?: string | null;
}

/** 115 账号能力自检的五项，见 app/routes/integrations.py 的 capability_response()。 */
export interface Pan115Capabilities {
  account: string;
  files: string;
  folders: string;
  receiveHistory: string;
  shareReceive: string;
}

/**
 * 一块云盘，见 app/routes/integrations.py 的 GET /drives。pan115 特有的那几个
 * 字段（凭证与能力自检）只在 kind === "pan115" 时才会有。
 */
export interface Drive {
  id: string;
  name: string;
  kind: string;
  isDefault: boolean;
  createdAt: string;
  cookieConfigured: boolean;
  tokenConfigured: boolean;
  credentialValid?: boolean | null;
  loginApp?: string;
  credentialSource?: string | null;
  userAgentConfigured?: boolean;
  capabilities?: Pan115Capabilities;
  capabilityCheckedAt?: string | null;
  capabilityErrorCode?: string | null;
}

/** 一台 Emby 服务器，见 app/routes/integrations.py 的 GET /servers。 */
export interface EmbyServer {
  id: string;
  name: string;
  kind: string;
  url: string;
  redirectPort: number;
  isDefault: boolean;
  createdAt: string;
  apiKeyConfigured: boolean;
}

/** 某台 Emby 服务器下可选的媒体库，见 app/services/emby.py 的 MediaLibrary.to_dict()。 */
export interface ServerLibraryOption {
  id: string;
  name: string;
  kind: string;
}

/** 分类 → Emby 媒体库的映射，见 app/pipeline_store.py 的 mappings()。 */
export interface LibraryMapping {
  serverId: string;
  category: string;
  libraryId: string;
  libraryName: string;
  localRoot: string;
}

/**
 * 媒体库一行，见 app/pipeline_store.py 的 media_page()：emby_media_snapshot 原始列
 * 加上一批按订阅、任务、TMDB 缓存实时算出来的统计字段。
 */
export interface LibraryItem {
  id: string;
  serverId: string;
  libraryId: string;
  libraryName?: string | null;
  embyItemId: string;
  tmdbId?: number | null;
  title: string;
  kind: string;
  category?: string | null;
  posterURL?: string | null;
  overview?: string | null;
  productionYear?: number | null;
  runtimeMinutes?: number | null;
  path?: string | null;
  syncedAt: string;
  status: string;
  presentEpisodeCount: number;
  expectedEpisodeCount: number;
  expectedEpisodeCountKnown: boolean;
  missingEpisodeCount: number;
  activeTaskCount: number;
  subscriptionTracked: boolean;
  airingStatus?: string | null;
  latestEpisodeSeason?: number | null;
  latestEpisodeNumber?: number | null;
  latestEpisodeSource?: "tmdb" | "emby" | null;
}

/** 媒体库筛选栏里的 Emby 媒体库选项，见 app/pipeline_store.py 的 library_options()。 */
export interface LibraryOption {
  serverId: string;
  libraryId: string;
  libraryName: string;
  itemCount: number;
}

/** 媒体详情页的一行剧集状态，见 app/routes/product.py 的 _episode_rows()。 */
export interface LibraryEpisode {
  season: number;
  episode: number;
  title?: string | null;
  airDate?: string | null;
  aired: boolean;
  status: string;
  embyItemId?: string | null;
  taskId?: string | null;
}

/** 预热在这部媒体上跑到哪了，见 app/services/resource_catalog 的 prewarm_state()。 */
export interface LibraryPrewarmState {
  status: string;
  lastCompletedAt: string | null;
  resultCount: number;
}

export interface LibraryDetail extends LibraryItem {
  episodes: LibraryEpisode[];
  prewarm: LibraryPrewarmState;
}

/** 一条候选资源指向的某个来源，见 app/pipeline_store.py 的 candidates()。 */
export interface TaskCandidateSource {
  provider: string;
  name: string;
  sourceUrl?: string | null;
  publishedAt?: string | null;
  trustScore: number;
  accessCode?: string | null;
  accessCodeConfigured: boolean;
  accessCodeState: string;
  accessCodeReviewRequired: boolean;
  transferType: string;
  transferLabel: string;
}

/** 一条候选资源，resource_candidate 表原始列加上 candidates() 里算出来的字段。 */
export interface TaskCandidate {
  id: string;
  taskId: string;
  title: string;
  url: string;
  transferType: string;
  transferLabel: string;
  urlHash: string;
  source: string;
  titleMatched: boolean;
  seasonMatched: boolean;
  episodeMatched: boolean;
  highConfidence: boolean;
  publishedAt?: string | null;
  workTitle?: string | null;
  selected: boolean;
  createdAt: string;
  resolution?: string | null;
  videoCodec?: string | null;
  dynamicRange?: string | null;
  qualityScore: number;
  resourceId?: string | null;
  originId?: string | null;
  shareHash?: string | null;
  sources: TaskCandidateSource[];
  matchReasons: string[];
  autoExcluded: boolean;
  sourceCount: number;
  coverageKind?: string | null;
  coveredEpisodeCount?: number;
  linkState?: string;
  linkSummary?: string | null;
  linkCheckedAt?: string | null;
  linkExpiresAt?: string | null;
  linkCacheHit?: boolean;
  linkCheckApplicable: boolean;
  accessCodeConfigured: boolean;
  accessCode?: string | null;
  shareURL: string;
  transferUrl: string;
  // 只有 catalog 里存在展示画像时才补上，见 _attach_display_names()。
  displayName?: string;
  displayTitle?: string;
  coverageLabel?: string;
  structuredKind?: string;
}

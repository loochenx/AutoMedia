import type { components } from "./generated/api";

export const stateLabels: Record<string, string> = {
  moved: "已移动",
  ready: "就绪",
  invalid: "无效",
  ok: "正常",
  unverified: "未核验",
  unknown: "未验证",
  unknown_signature: "签名未知",
  unsigned: "未签名",
  foreign: "外部来源",
  rate_limited: "请求受限",
  unsupported: "不支持",
  network_error: "网络异常",
  queued: "排队中",
  running: "执行中",
  waiting_user: "待处理",
  waiting_resource: "等待资源",
  waiting_retry: "待重试",
  succeeded: "成功",
  completed: "已完成",
  adopted: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const episodePipelineLabels = {
  pending_search: "待检索",
  searching: "检索中",
  waiting_resource: "等待资源",
  awaiting_selection: "待选源",
  pending_transfer: "待转存",
  transferring: "转存中",
  pending_organize: "待整理",
  organizing: "整理中",
  pending_strm: "待生成 STRM",
  generating_strm: "生成 STRM",
  pending_delivery: "待交付",
  awaiting_delivery: "待确认",
};

export const pipelineStageLabels: Record<string, string> = {
  source_issues: "已跳过部分来源",
  gap_partial: "部分检索未完成",
  gap_unconfigured: "未配置可用来源",
  gap_empty: "本轮未找到资源",
  gap_hits: "检索渠道有返回",
  gap_skipped: "本轮未检索",
  gap_finished: "本轮检索已结束",
  asset_register: "目录登记",
  asset_scan: "资产扫描",
  asset_publish: "索引更新",
  search: "检索",
  transfer: "转存",
  organize: "整理",
  strm: "生成 STRM",
  delivery: "交付",
  ...episodePipelineLabels,
  completed: "已入库",
  adopted: "已入库",
  queued: "排队中",
  starting: "启动中",
  fetch: "检索中",
  sync: "同步中",
  clear: "清理中",
  classify: "归类中",
  reconcile: "缺集核对",
  resource_numbering: "资源编号",
  inventory: "库存核对",
  prewarm: "资源预热",
};

export const episodeStatusLabels: Record<string, string> = {
  missing: "缺集",
  queued: stateLabels.queued,
  running: stateLabels.running,
  waiting_user: stateLabels.waiting_user,
  succeeded: stateLabels.succeeded,
  unverified: "库存待核对",
  not_aired: "待播出",
  air_date_unknown: "排期待确认",
  not_in_library: "未入库",
  ...episodePipelineLabels,
  delivery_held: "交付暂停",
  completed: "已入库",
  adopted: "已入库",
  failed: "失败",
  cancelled: "已取消",
};

export function numberingStatusLabel(status: string, reason: string, unseasoned = false): string {
  if (reason === "cross_season_numbering") return "跨季编号待核对";
  if (reason === "file_observation_conflict") return "文件观测冲突";
  if (["primary_tmdb_required", "native_output_coordinate_missing"].includes(reason)) return "主 TMDB／输出坐标待确认";
  if (reason === "source_changed") return "原始声明已变化";
  if (status === "resolved") return unseasoned ? "唯一匹配推断" : "编号已对应";
  return ({ ambiguous: "编号多解", metadata_incomplete: "元数据待补齐", conflict: "编号待核对", excluded: "已排除" } as Record<string, string>)[status] || "待核对";
}

export { episodeCode as episodeCoordinateLabel };

export const externalSourceErrors: Record<string, string> = {
  unauthorized: "认证失败",
  rate_limited: "请求受限，等待重试",
  unavailable: "连接失败",
  invalid_feed: "格式无法识别",
  unsupported_search: "不支持关键词搜索",
  too_large: "响应超限",
  credentials_missing: "请重新填写地址和密钥",
};

export function transferWatchLabel(reason?: string | null): string | null {
  if (reason === "no_selectable_source") return "等待其他来源";
  if (reason === "incomplete_history") return "历史清单不完整";
  if (reason === "record" || reason === "historical_transfer") return "转存记录";
  return null;
}

export const gapGroupLabels = {
  all: "全部",
  waiting: "待补搜",
  unavailable: "暂无资源",
  review: "待核对",
  protected: "转存记录",
  processing: "处理中",
};

export const jobAttentionLabels = {
  episode_mapping: "剧集编号",
  original_transfer: "原转存",
  original_file: "原转存文件",
};

export const resourceWaitLabels: Record<components["schemas"]["ResourceWait"]["reason"], string> = {
  no_verified_resource: "暂无已核对资源",
  source_numbering: "本剧有来源待核对编号",
  link_backoff: "资源链接已判为失效",
};

// 手动补集的预览表：每一行说的是「这一集在这个包里是什么处境」。
const packRowStatusLabels: Record<string, string> = {
  identity_review: "剧集身份待核对",
  matched: "已匹配",
  season_unknown: "季号不明",
  merged: "多集合并",
  missing: "未找到",
};

const linkStateLabels: Record<string, string> = {
  ok: "可用",
  unchecked: "待检测",
  bad: "临时失效",
  locked: "缺访问码",
  uncertain: "待核对",
  unsupported: "不支持",
  suspected_invalid: "疑似失效",
  permanent_invalid: "永久失效",
  no_active_source: "无可用源",
  not_applicable: "链接无需检测",
};

export const transferReviewLabels = {
  prior_download: { action: "查看旧文件记录", reason: "同一资源有过下载记录，尚未核实能否用于本集" },
  timeout: { action: "检查下载目录", reason: "等待转存超时，需要确认文件是否已到达" },
  record: { action: "查看转存记录", reason: "原请求的处理结果未确认" },
  files: { action: "查看文件处理方式", reason: "查看原转存记录与可用操作" },
  unknown: { action: "查看转存情况", reason: "需要核对上次转存的结果" },
} as const;

const transferStateLabels: Record<string, string> = {
  preparing: "准备中",
  polling: "正在确认结果",
  unknown_remote: "远端结果未确认",
  ready: "待整理",
  cleaned: "临时文件已清理",
  submitted: "115 已受理",
  prior_result_unverified: "已有下载记录，结果待核实",
  submission_unknown: "提交结果未确认",
  waiting_confirmation: "待 115 确认",
  discovered: "已发现文件",
  completed: "转存完成",
  failed: "转存失败",
  timed_out: "转存超时",
  cancelled: "转存已取消",
  reconciling: "结果核对",
  duplicate_unresolved: "提示重复，文件未确认",
  superseded: "已替代",
  already_received: "提示已转存",
  provider_completed: "已完成，待查文件",
  pending: "待转存",
  submitting: "提交转存",
  transferring: "转存中",
};

const providerStateLabels: Record<string, string> = {
  pending: "处理中",
  completed: "已完成",
  failed: "失败",
  not_found: "未找到记录",
  unknown: "待确认",
  duplicate: "核对中",
  already_received: "重复待核对",
  processing: "处理中",
  queued: "排队中",
};

export const transferDiagnosticStageLabels: Record<string, string> = {
  created: "已创建", submit_authorized: "已取得提交许可", submitted: "旧记录，提交结果未确认",
  submit_prepared: "已准备提交", transfer_snapshot: "本地记录", reservation_outcome: "本地回执",
  provider_check: "已核对 115 状态", receive_check: "已核对接收结果",
  provider_terminal: "已记录处理结束", provider_receipt: "本地回执",
};

const sourceLabels: Record<string, string> = {
  manual: "手动",
  scheduled: "定时",
  subscription: "订阅",
  system: "系统",
  migration: "迁移",
};

// Operation ID 与后端目录保持一致。
export const operationGroupLabels = {
  media: "媒体库",
  resources: "资源",
  maintenance: "文件与元数据",
};

const operationLabels: Record<string, { name: string; hint: string }> = {
  "subscription.reconcile": {
    name: "订阅缺集核对",
    hint: "核对库存，检索缺集。",
  },
  "resource.refresh": {
    name: "订阅资源刷新",
    hint: "定时刷新电影资源，剧集按缺集情况分批补搜。关闭后停止自动补搜。",
  },
  "temp.organize.preview": {
    name: "整理 115 临时目录（预演）",
    hint: "预览整理结果，不改文件。",
  },
  "temp.organize": {
    name: "整理 115 临时目录",
    hint: "淘汰版本移入 115 回收站；清理对应 STRM/NFO、杂项和空目录。",
  },
  "strm.rebuild": {
    name: "重建 STRM",
    hint: "按任务记录更新已有 STRM 地址。",
  },
  "strm.generate.preview": {
    name: "全量生成 STRM（预览）",
    hint: "对比 115 目录，不写文件。",
  },
  "strm.generate.apply": {
    name: "全量生成 STRM（写入）",
    hint: "补齐缺失 STRM 并更新地址，保留其他工具的文件。",
  },
  "metadata.rebuild": {
    name: "重建元数据",
    hint: "补齐缺失 NFO 与海报。",
  },
  "metadata.force": {
    name: "强制重刮元数据",
    hint: "覆盖现有 NFO 与海报。",
  },
  "telegram.index.recent": {
    name: "索引最近消息",
    hint: "索引已启用频道近 30 天的 115 资源。",
  },
  "telegram.accesscode.backfill": {
    name: "访问码回填",
    hint: "补全缺失访问码。",
  },
  "telegram.accesscode.reconcile": {
    name: "访问码对账",
    hint: "核对多网盘访问码。",
  },
};

export const logLevelLabels: Record<string, string> = {
  DEBUG: "调试",
  INFO: "信息",
  WARNING: "警告",
  ERROR: "错误",
  CRITICAL: "严重",
};

export const validationResultLabels: Record<string, string> = {
  completed: "检测完成",
  ok: "链接可用",
  bad: "链接失效",
  locked: "缺访问码",
  uncertain: "待核对",
  unsupported: "不支持",
  restored: "已恢复",
  share_expired: "分享已过期",
  share_cancelled: "分享已取消",
  share_unavailable_confirmed: "双源确认失效",
  share_receive_rejected: "115 拒绝转存",
  share_not_receivable: "可浏览但拒绝转存",
  pansou_blocked: "预检未通过",
  access_code_invalid: "访问码无效",
  credential_invalid: "115 凭证失效",
  not_restored: "未恢复",
  legacy_import: "历史记录导入",
};

export function stateLabel(value?: string | null): string {
  return (value && stateLabels[value]) || value || "未知";
}

export function pipelineStageLabel(value?: string | null): string {
  return value && Object.hasOwn(pipelineStageLabels, value) ? pipelineStageLabels[value] : "";
}

/** Historical workflow event; a missing local stage is not live progress. */
export function pipelineEventLabel(stage?: string | null, state?: string | null): string {
  return pipelineStageLabel(stage)
    || (state && Object.hasOwn(stateLabels, state) && stateLabels[state])
    || pipelineStageLabel(state) || "执行记录";
}

export function episodeStatusLabel(value?: string | null): string {
  return (value && episodeStatusLabels[value]) || "未知";
}

/** 资源使用的另一套编号。 */
export function episodeAliasLabel(
  aliases?: { season: number; episode: number }[] | null,
): string {
  if (!aliases?.length) return "";
  const spelled = aliases.map(({ season, episode }) => episodeCode(season, episode));
  return `别名：${spelled.join("、")}`;
}

export function episodeCode(season: number, episode: number): string {
  return `S${String(season).padStart(2, "0")}E${String(episode).padStart(2, "0")}`;
}

export function episodeOutputLabel(output: components["schemas"]["NativeEpisodeOutput"]): string {
  return `${episodeCode(output.season, output.episode)} · TMDB ${output.tmdbId}`;
}

export function packRowStatusLabel(value?: string | null): string {
  return (value && packRowStatusLabels[value]) || "未知";
}

export function fileSizeLabel(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value >= 10 || unit === 0 ? Math.round(value) : value.toFixed(1)} ${units[unit]}`;
}

export function linkStateLabel(value?: string | null): string {
  return (value && linkStateLabels[value]) || "未知";
}

export function transferStateLabel(value?: string | null): string {
  return (value && transferStateLabels[value]) || "待确认";
}

export function providerStateLabel(value?: string | null): string {
  return (value && providerStateLabels[value]) || "待确认";
}

export function operationName(id: string): string {
  return operationLabels[id]?.name || id;
}

export const assetRootHealthLabels: Record<string, string> = {
  initializing: "待首次扫描", healthy: "目录可用", unavailable: "目录不可用",
  incomplete: "扫描未完成", needs_review: "目录待复核",
};
export const assetInventoryLabels: Record<string, string> = {
  unverified: "库存待核对", initializing: "尚无完整索引", current: "索引有效", stale: "索引已过期", unknown: "库存待核对",
};

export const subscriptionInventoryBlockLabels = {
  not_configured: "请先登记并选用本地媒体目录",
  binding_unavailable: "媒体目录挂载或绑定不可用，请核对原目录",
  scan_required: "尚无完整的库存扫描，请先扫描媒体目录",
  scan_in_progress: "正在扫描媒体目录，等待完整库存",
  scan_stale: "库存扫描已过期，请重新扫描",
  scan_review: "本地库存有问题项，请核对扫描结果",
  scan_changed: "本地库存扫描或文件已变化，等待重新核对",
  identity_backfill_pending: "正在核对当前库存的剧集编号",
};
export const assetScanLabels: Record<string, string> = {
  running: "正在扫描", staged: "等待发布", published: "已发布", incomplete: "扫描不完整",
  rejected: "未发布", abandoned: "扫描已中断", failed: "扫描失败", cancelled: "已取消", delivery: "交付登记",
};
export const assetObservationLabels: Record<string, string> = {
  foreign: "外部来源", unsigned: "未签名", unknown_signature: "签名未知", unverified: "未核验",
  verified: "签名已验证", unidentified: "身份待核对", invalid: "文件无效",
  external: "外部链接", signature_unchecked: "签名未验证",
};
export const assetPresenceLabels: Record<string, string> = {
  unverified:"尚未核实", present: "文件存在", missing_candidate: "疑似缺失", missing_confirmed: "已确认缺失",
};
const assetIssueLabels: Record<string, string> = {
  identity_conflict: "媒体身份冲突", identity_missing: "缺少媒体身份", episode_identity_missing: "缺少季集信息",
  invalid_strm_signature: "STRM 签名无效", invalid_strm_content: "STRM 内容无效",
  invalid_strm_target: "STRM 地址无效", ambiguous_strm_target: "STRM 地址信息有歧义",
  nfo_invalid: "NFO 无法解析", nfo_entities_not_allowed: "NFO 含不支持的实体声明",
  nfo_type_unsupported: "NFO 类型不支持", multiple_episodes_unsupported: "多集文件需人工核对",
  task_file_changed: "文件与任务凭据不一致", file_unavailable: "文件无法读取",
  file_too_large: "文件超过读取上限", file_changed_during_read: "读取期间文件发生变化",
  root_unverified: "未能核实当前媒体目录", missing_on_disk: "盘点时未找到有效文件",
  root_unavailable: "目录无法访问", root_path_unsafe: "目录路径包含链接",
  root_marker_missing: "目录标识缺失", root_marker_invalid: "目录标识无效",
  root_binding_changed: "目录绑定发生变化", root_changed: "扫描期间目录被替换",
  directory_changed_during_scan: "扫描期间目录内容发生变化", directory_unavailable: "子目录无法读取",
  entry_unavailable: "目录条目无法读取", symlink_not_followed: "跳过符号链接",
  not_regular_file: "文件类型不支持", scan_limit_exceeded: "目录超过扫描上限",
  mass_disappearance: "大量文件消失，保留上次索引", local_change_during_scan: "扫描期间出现新的本地变更",
  local_mutation_file_changed: "修改期间文件已变化", local_mutation_conflict: "文件修改结果需核对",
  local_mutation_pending: "存在尚未完成的本地修改",
  local_change_pending: "等待核对本地变更", scan_incomplete: "扫描不完整，保留上次索引",
  scan_interrupted: "扫描中断，保留上次索引", scan_lease_expired: "扫描超时，保留上次索引",
  scan_cancelled: "扫描已取消", scan_running: "扫描中，保留上次索引",
};
export function assetIssueLabel(reason: string): string {
  return assetIssueLabels[reason] || "其他问题，需核对";
}

export function operationHint(id: string): string {
  return operationLabels[id]?.hint || "";
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

/** 只翻译支持的 Cron 格式，其余原样显示。 */
export function cronLabel(value?: string | null): string {
  if (!value) return "未设定";
  const parts = value.trim().split(/\s+/);
  if (parts.length !== 5) return value;
  const [minute, hour, day, month, weekday] = parts;
  if (day !== "*" || month !== "*") return value;
  const numeric = (text: string) => /^\d+$/.test(text);
  const clock = `${hour.padStart(2, "0")}:${minute.padStart(2, "0")}`;
  if (numeric(minute) && numeric(hour)) {
    if (weekday === "*") return `每天 ${clock}`;
    if (numeric(weekday) && Number(weekday) <= 7) return `每${WEEKDAYS[Number(weekday) % 7]} ${clock}`;
    return value;
  }
  if (weekday !== "*") return value;
  const everyHours = /^\*\/(\d+)$/.exec(hour);
  if (everyHours && numeric(minute)) return `每 ${everyHours[1]} 小时（第 ${Number(minute)} 分）`;
  const everyMinutes = /^\*\/(\d+)$/.exec(minute);
  if (everyMinutes && hour === "*") return `每 ${everyMinutes[1]} 分钟`;
  return value;
}

export function sourceLabel(value?: string | null): string {
  if (!value) return "未知来源";
  if (value.startsWith("tg:")) return `Telegram · ${value.slice(3)}`;
  if (value === "torznab") return "Torznab";
  if (value === "rss") return "RSS / Atom";
  if (value === "pansou") return "PanSou";
  if (value === "telegram") return "Telegram";
  if (value.startsWith("manual")) return "手动";
  if (value.startsWith("scheduled")) return "定时";
  return sourceLabels[value] || value;
}

// 链接类型与转存方式分别展示。
const LINK_KIND_LABELS: Record<string, string> = {
  share: "115 分享",
  ed2k: "电驴",
  magnet: "磁力",
};

export function linkKindLabel(value?: string | null): string {
  return LINK_KIND_LABELS[value || ""] || "未知链接";
}

export function mediaTypeLabel(value?: string | null): string {
  return ({
    tv: "剧集",
    movie: "电影",
    anime: "动漫",
    variety: "综艺",
  } as Record<string, string>)[value || ""] || value || "未分类";
}

export function dateTimeLabel(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString("zh-CN");
}

const TMDB_HOST_LABELS: Record<string, string> = {
  "https://api.tmdb.org/3": "api.tmdb.org（官方备用域名，国内可直连）",
  "https://api.themoviedb.org/3": "api.themoviedb.org（官方主域名）",
};

export function tmdbHostLabel(value?: string | null): string {
  if (!value) return "—";
  // 一个不在名单里的值只可能来自手改 config.json，原样列出来，别让下拉把它吃掉。
  return TMDB_HOST_LABELS[value] || `${value}（自定义）`;
}

// 兼容旧后端，并保留当前自定义地址。
export function tmdbHostOptions(choices?: string[] | null, current?: string | null): string[] {
  const options = choices?.length ? [...choices] : Object.keys(TMDB_HOST_LABELS);
  if (current && !options.includes(current)) options.push(current);
  return options;
}

// 删除确认需要保留具体判断依据。
const STRM_ORPHAN_REASONS: Record<string, string> = {
  relocated: "云端文件已换名字",
  missing_cloud_file: "云端已无此文件",
  foreign: "非本服务写入",
};

export function strmOrphanReasonLabel(value?: string | null): string {
  if (!value) return "未知";
  return STRM_ORPHAN_REASONS[value] || value;
}

const UPDATE_PHASE_LABELS: Record<string, string> = {
  idle: "尚未更新", queued: "已排队", checking: "检查版本", pulling: "下载更新",
  waiting_idle: "等待任务结束", backing_up: "准备更新", validating: "验证更新",
  updating: "更新服务", restarting: "启动服务", handing_over: "交接控制器", recovering: "恢复服务", cleaning: "清理临时文件",
  succeeded: "已完成", failed: "更新失败",
};

export function updatePhaseLabel(value: string): string {
  return UPDATE_PHASE_LABELS[value] || value;
}

export function updateStageLabel(value?: string | null): string {
  return ({ image_backup: "备份恢复镜像", data_backup: "备份数据", candidate_migration: "验证副本迁移",
    normal_probe: "验证正常镜像", hold_probe: "验证恢复镜像", cutover_backup: "准备切换",
    migration: "迁移当前数据", startup: "启动并检查服务" } as Record<string, string>)[value || ""] || "";
}

export const updateAvailabilityLabels = {
  latest: "未发现更新", unchecked: "待检查", available: "有更新", unavailable: "不可更新", nas: "需在飞牛更新",
};

export const nasMigrationStateLabels = {
  ready: "预检通过", running: "迁移中", blocked: "等待处理", failed: "迁移未完成", succeeded: "迁移已验证",
};

export const nasMigrationStageLabels = {
  inspect: "检查数据库", idle: "核对在途作业", snapshot: "创建数据库副本", candidate: "验证副本迁移",
  checkpoint: "核对恢复检查点", apply: "迁移当前数据库", verify: "核对迁移结果", complete: "检查完成",
};

export const nasMigrationCodeLabels = {
  legacy_database: "检测到旧名称的数据库，请核对数据库文件和挂载。",
  database_missing: "找不到当前安装的数据库，请核对数据卷。",
  database_unreadable: "无法读取数据库或确认已应用的迁移。",
  database_requires_newer_image: "数据库已应用目标镜像不认识的迁移。",
  busy: "仍有在途任务或排队作业。",
  candidate_schema_mismatch: "数据库副本的迁移版本不符合目标镜像。",
  candidate_migration_changed_facts: "数据库副本迁移后的业务记录核对失败。",
  migration_checkpoint_mismatch: "保存的检查点与目标镜像或原始快照不匹配。",
  live_migration_changed_facts: "当前数据库迁移后的业务记录核对失败。",
  migration_pending: "检测到同版本尚未完成的数据库迁移。",
  storage_full: "存储空间不足。",
  permission_denied: "目标目录不可访问，请核对数据卷权限。",
  migration_failed: "数据库预检或迁移未完成。",
};

export function updateComponentLabel(value: string): string {
  return ({ automedia: "AutoMedia", "drivemby-agent": "官方 Agent", pansou: "PanSou" } as Record<string, string>)[value] || value;
}

export function updateStepLabel(value: string): string {
  return ({ pending: "待执行", running: "执行中", succeeded: "已完成", failed: "失败", recovered: "已恢复", skipped: "已跳过" } as Record<string, string>)[value] || value;
}

export function updateVersionLabel(value?: string | null): string {
  const version = value?.match(/^v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-beta\.[a-f0-9]{12}|-(?:alpha|beta|rc)\.(?:0|[1-9][0-9]*))?)$/);
  if (value?.match(/^滚动构建 \d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$/)) return value;
  if (value?.match(/^Tag (?:latest|main|master|stable|edge|nightly|dev|beta|alpha|rc|release)(?: · 构建 \d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))?$/)) return value;
  return version ? `v${version[1]}` : "未知版本";
}

export const subscriptionStatusLabels = {
  tracking: "追更中",
  missing: "缺集",
  done: "已完成",
  archived: "已归档",
  paused: "已暂停",
  unreleased: "未上映",
  awaitingImport: "待入库",
};
export function nativeMappingLabel(state: "mapped" | "unmapped" | "conflict" | "pending"): string {
  return { mapped: "已有输出对应", unmapped: "输出坐标待确认", conflict: "原生身份冲突", pending: "身份资料待补齐" }[state];
}

export const upgradeLabels: Record<string,string> = {
  ...stateLabels, preview: "预览", review: "待确认", satisfied: "已达标", search: "暂无候选",
  superseded: "已被新结果替代", protected: "保护中", kept: "已保留", restored: "已恢复", candidate: "候选", delivered: "已交付",
  authorized: "已授权", executing: "执行中", uncertain: "待核对", verified: "已核验", transferring: "获取中",
  upgrade: "目标规格提升", unchanged: "未确认提升", unknown: "规格不明", ownership: "需确认文件归属",
  probe_required: "需核验实际规格", verified_candidate: "候选规格已核验", verify_operation: "需核对原操作", conflict: "身份冲突",
  no_candidate: "暂无候选", file_not_matched: "未找到文件", provider_unconfirmed: "原请求待核对",
  file_identity_unconfirmed: "文件待确认", file_target_conflict: "编号冲突", skipped: "已跳过",
  pending: "等待处理", incomplete: "清单不完整", not_found: "未找到记录", restoring: "恢复中",
};

export const strmQuarantineLabels = {
  preview: "待确认", moving: "正在移入", held: "已隔离", restoring: "正在恢复",
  restored: "已恢复", review: "结果待核对", rejected: "未移动",
};

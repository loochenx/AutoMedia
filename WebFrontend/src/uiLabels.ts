export const stateLabels: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  waiting_user: "等待人工",
  waiting_resource: "等待资源",
  waiting_retry: "等待重试",
  succeeded: "成功",
  completed: "已完成",
  // 收编的任务也是入库了，界面上跟自己跑完的不作区分。
  adopted: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export const pipelineStageLabels: Record<string, string> = {
  search: "检索",
  transfer: "转存",
  organize: "整理",
  strm: "生成 STRM",
  emby: "Emby 入库",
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
  pending_emby: "待 Emby 入库",
  awaiting_emby: "确认 Emby 入库",
  completed: "已入库",
  adopted: "已入库",
  queued: "排队中",
  starting: "启动中",
  fetch: "检索中",
  sync: "同步中",
  clear: "清理中",
  classify: "归类中",
  reconcile: "缺集核对",
  prewarm: "资源预热",
};

export const episodeStatusLabels: Record<string, string> = {
  not_aired: "未播出",
  not_in_library: "未入库",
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
  pending_emby: "待 Emby 入库",
  awaiting_emby: "确认 Emby 入库",
  completed: "已入库",
  adopted: "已入库",
  failed: "失败",
  cancelled: "已取消",
};

// 手动补集的预览表：每一行说的是「这一集在这个包里是什么处境」。
export const packRowStatusLabels: Record<string, string> = {
  matched: "已对上",
  season_unknown: "季号不明",
  merged: "多集合并",
  missing: "包里没有",
};

export const linkStateLabels: Record<string, string> = {
  ok: "可用",
  unchecked: "待检测",
  bad: "临时失效",
  locked: "需要访问码",
  uncertain: "状态不确定",
  unsupported: "格式不支持",
  suspected_invalid: "疑似失效",
  permanent_invalid: "永久失效",
  no_active_source: "无有效来源",
  not_applicable: "无需检测",
};

export const transferStateLabels: Record<string, string> = {
  submitted: "提交成功",
  waiting_confirmation: "等待 115 确认",
  discovered: "已发现文件",
  completed: "转存完成",
  failed: "转存失败",
  timed_out: "转存超时",
  reconciling: "核验转存结果",
  duplicate_unresolved: "已提示转存过，未找到文件",
  superseded: "已由新转存替代",
  already_received: "115 已提示转存过",
  provider_completed: "115 已完成，等待目录文件",
  pending: "等待转存",
  submitting: "提交转存",
  transferring: "转存中",
};

export const providerStateLabels: Record<string, string> = {
  pending: "处理中",
  completed: "已完成",
  failed: "失败",
  not_found: "暂未找到记录",
  unknown: "等待确认",
  duplicate: "结果待确认，正在核验",
  already_received: "已提示转存过，正在核验",
  processing: "处理中",
  queued: "排队中",
};

export const sourceLabels: Record<string, string> = {
  manual: "手动",
  scheduled: "定时",
  subscription: "订阅",
  system: "系统",
  migration: "迁移",
};

// 可触发作业的显示名与一句话说明。后端 app/job_center/operations.py 里的
// 目录表定义「有哪些作业」，这里定义「它们在界面上叫什么」——两边的 id
// 必须一一对应，tests/test_frontend_security.py 守着这条。
// 「计划与维护」分三段，问的是「这件事动的是什么」：先把三边对上，再补料，
// 最后才是会真的改文件的那些。危险动作排在最后一段不是巧合。
export const operationGroupLabels: Record<string, { name: string; hint: string }> = {
  media: { name: "媒体库", hint: "让订阅、TMDB 与 Emby 三边对上。" },
  resources: { name: "资源", hint: "往资源库里补料，供检索时挑选。" },
  maintenance: { name: "文件与元数据", hint: "动 115 与本地媒体盘上的文件、STRM 和刮削结果。" },
};

export const operationLabels: Record<string, { name: string; hint: string }> = {
  "emby.sync": {
    name: "同步 Emby 媒体库",
    hint: "重新读一遍 Emby，更新库里已有哪些剧集。",
  },
  "subscription.reconcile": {
    name: "订阅缺集核对",
    hint: "对每个订阅比一遍 TMDB 与媒体库，缺的集排进检索。",
  },
  "resource.refresh": {
    name: "订阅资源刷新",
    hint: "按预算向 PanSou 查一轮，补充候选资源。",
  },
  "temp.organize.preview": {
    name: "整理 115 临时目录（预演）",
    hint: "把这次会搬走、会删掉、会跳过的文件逐个列出来，不动任何文件。",
  },
  "temp.organize": {
    name: "整理 115 临时目录",
    hint: "认领残留文件、和库里的同集比一比，输掉的那份删进 115 回收站，再清掉杂项与空目录。",
  },
  "strm.rebuild": {
    name: "重建 STRM",
    hint: "按任务记录重写已有的 .strm 地址，不新增文件。",
  },
  "strm.generate.preview": {
    name: "全量生成 STRM（预览）",
    hint: "比对 115 媒体目录与本地，只报告差异，不写盘。",
  },
  "strm.generate.apply": {
    name: "全量生成 STRM（写入）",
    hint: "补齐缺失的 .strm 并修正地址过期的。其它工具写入的文件不会动。",
  },
  "metadata.rebuild": {
    name: "重建元数据",
    hint: "为缺少 NFO 或海报的媒体目录补齐。",
  },
  "metadata.force": {
    name: "强制重刮元数据",
    hint: "覆盖所有媒体目录已有的 NFO 与海报。",
  },
  "telegram.index.recent": {
    name: "索引最近消息",
    hint: "把已启用频道近 30 天的 115 资源收进资源库。",
  },
  "telegram.accesscode.backfill": {
    name: "访问码回填",
    hint: "回头读一遍缺访问码的资源来源，把码补上。",
  },
  "telegram.accesscode.reconcile": {
    name: "访问码对账",
    hint: "复核多网盘来源的访问码，纠正配错的。",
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
  locked: "需要访问码",
  uncertain: "状态不确定",
  unsupported: "格式不支持",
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
  return (value && stateLabels[value]) || value || "未知状态";
}

export function pipelineStageLabel(value?: string | null): string {
  return (value && pipelineStageLabels[value]) || "处理中";
}

export function episodeStatusLabel(value?: string | null): string {
  return (value && episodeStatusLabels[value]) || "状态未知";
}

/** 这一集的别名：资源里写的另一套编号。没有就什么都不写——「无」也是一句要读的话。 */
export function episodeAliasLabel(
  aliases?: { season: number; episode: number }[] | null,
): string {
  if (!aliases?.length) return "";
  const spelled = aliases.map(
    ({ season, episode }) =>
      `S${String(season).padStart(2, "0")}E${String(episode).padStart(2, "0")}`,
  );
  return `别名：${spelled.join("、")}`;
}

export function packRowStatusLabel(value?: string | null): string {
  return (value && packRowStatusLabels[value]) || "状态未知";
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
  return (value && linkStateLabels[value]) || "状态未知";
}

export function transferStateLabel(value?: string | null): string {
  return (value && transferStateLabels[value]) || "等待确认";
}

export function providerStateLabel(value?: string | null): string {
  return (value && providerStateLabels[value]) || "等待确认";
}

export function operationName(id: string): string {
  return operationLabels[id]?.name || id;
}

export function operationHint(id: string): string {
  return operationLabels[id]?.hint || "";
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

/**
 * Cron 表达式给人看。只翻译我们自己排得出来的那几种式子——「每天 04:40」
 * 「每 30 分钟」——别的原样显示：猜错一个周期比不翻译更糟。
 */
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
  if (value === "pansou") return "PanSou";
  if (value === "telegram") return "Telegram";
  if (value.startsWith("manual")) return "手动";
  if (value.startsWith("scheduled")) return "定时";
  return sourceLabels[value] || value;
}

// 一条链接是什么，和系统拿它做什么，是两句话：这里说前者（115 分享 / 电驴 /
// 磁力），resourceParts 的 transferLabel 说后者（转存 / 115 离线下载）。贴进
// 一段消息的时候要先认出手里是什么，才谈得上它会被怎么处理。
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

/** 「23 分钟后」比一串年月日时分好读——要回答的是「还有多久」。 */
export function countdownLabel(value?: string | null): string {
  if (!value) return "—";
  const target = new Date(value).valueOf();
  if (Number.isNaN(target)) return value;
  const minutes = Math.round((target - Date.now()) / 60000);
  if (minutes <= 0) return "即将执行";
  if (minutes < 60) return `${minutes} 分钟后`;
  if (minutes < 60 * 24) return `${Math.round(minutes / 60)} 小时后`;
  return `${Math.round(minutes / (60 * 24))} 天后`;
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

// 候选列表本该由后端给，但后端比前端旧一个版本时它是 undefined——那时下拉不能
// 变成一个空框，更不能把正在用的地址从列表里漏掉，否则看上去像没配。
export function tmdbHostOptions(choices?: string[] | null, current?: string | null): string[] {
  const options = choices?.length ? [...choices] : Object.keys(TMDB_HOST_LABELS);
  if (current && !options.includes(current)) options.push(current);
  return options;
}

// 孤儿 STRM 的三种成因。删不删由用户决定，所以文案要说清「凭什么这么判断」，
// 而不只是给个分类名。
const STRM_ORPHAN_REASONS: Record<string, string> = {
  relocated: "云端文件已换名字",
  missing_cloud_file: "云端已无此文件",
  foreign: "非本服务写入",
};

export function strmOrphanReasonLabel(value?: string | null): string {
  if (!value) return "未知";
  return STRM_ORPHAN_REASONS[value] || value;
}

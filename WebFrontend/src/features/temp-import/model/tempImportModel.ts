import type {
  TempImportConflict as Conflict,
  TempImportGroupDetail as Detail,
  TempImportRunView as Summary,
} from "../../../types";

export const TEMP_IMPORT_STATUSES: Record<string, string> = {
  attention: "待处理",
  imported: "已入库",
  needs_identification: "待识别",
  recycle: "有冲突",
  unsupported: "暂不支持",
  failed: "失败",
  queued: "处理中",
  discovered: "待扫描",
  auto_ready: "待自动入库",
  all: "全部",
};

export const TEMP_IMPORT_FILTER_OPTIONS: Array<[string, string]> = [
  "attention",
  "imported",
  "needs_identification",
  "recycle",
  "unsupported",
  "failed",
  "all",
].map(key => [key, TEMP_IMPORT_STATUSES[key]]);

export function hasLiveWork(summary?: Summary) {
  return ["queued", "running", "waiting_retry"].includes(summary?.state || "") || (summary?.counts?.queued ?? 0) > 0;
}

export function groupActionLabel(status: string) {
  if (status === "needs_identification") return "选择作品";
  if (status === "recycle") return "核对冲突";
  if (status === "failed") return "查看失败原因";
  return status === "queued" ? "查看进度" : "查看结果";
}

export function optionalInteger(value: string, label: string, min: number, max: number) {
  if (!value.trim()) return undefined;
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number < min || number > max) {
    throw new Error(`${label}须填写 ${min} 到 ${max} 之间的整数`);
  }
  return number;
}

export type GroupConflict = { token?: string; detail: Conflict };

export type GroupDraft = {
  candidate: string;
  tmdbId: string;
  kind: string;
  category: string;
  season: string;
  offset: string;
  overrides: Record<string, { skip?: boolean; season?: string; episode?: string }>;
};

export type HistoricalPreview = {
  jobId: string;
  state: string;
  total: number;
  groups: { groupId: string; folder: string; title?: string }[];
  items: {
    fileId: string;
    source: { path: string };
    status: string;
    plan?: { cloudPath?: string };
    recycle?: string[];
    result?: { status?: string; actualPath?: string };
  }[];
};

export function initialDraft(group: Detail): GroupDraft {
  const selected = group.selection;
  const first = group.candidates[0];
  const kind = selected?.kind || first?.kind || "tv";
  return {
    candidate: !selected && first ? `${first.kind}:${first.id}` : "",
    tmdbId: selected ? String(selected.tmdbId) : first ? String(first.id) : "",
    kind,
    category: selected?.category || (kind === "movie" ? "电影" : "剧集"),
    season: "",
    offset: "",
    overrides: {},
  };
}

export function previousPreviewId(): string {
  try {
    return (
      window.localStorage.getItem("mediaauto.manual-temp-preview") ||
      window.localStorage.getItem("automedia.manual-temp-preview") ||
      ""
    );
  } catch {
    return "";
  }
}

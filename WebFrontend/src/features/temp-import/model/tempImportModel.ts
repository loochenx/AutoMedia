import type {
  TempImportRunView as Summary,
} from "../../../types";

export const TEMP_IMPORT_STATUSES: Record<string, string> = {
  attention: "待处理",
  imported: "已入库",
  selection_required: "选择文件",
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
  "selection_required",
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
  if (status === "selection_required") return "核对文件";
  if (status === "needs_identification") return "选择作品";
  if (status === "recycle") return "核对冲突";
  if (status === "failed") return "查看失败原因";
  return status === "queued" ? "查看进度" : "查看结果";
}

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

import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import { useDebouncedValue, useFilterNavigation } from "../../../hooks";
import { upgradeLabels } from "../../../uiLabels";
import type { RecycleDecision } from "../components/RecycleOperationReceipt";

export type StorageView = "files" | "recycle" | "transfers";

export type StorageItem = {
  id: string;
  path: string | null;
  original_path?: string;
  ownership?: string;
  state: string;
  version?: number;
  transfer_id?: string;
  work_title?: string;
  single_season?: number;
  single_episode?: number;
  delivered?: number;
  references_count?: number;
  size?: number;
  due_at?: string;
  files?: number;
  tasks?: number;
  asset_path?: string;
  canKeep?: boolean;
  canRestore?: boolean;
  restoreReason?: string;
  pendingVersionOperation?: string;
  restoreChoice?: {currentAssetId:string;currentPath:string;grantVersion:number;grantState?:string;canPreview:boolean;tmdbId:number;kind:"tv"|"movie";season:number};
  failure_code?: string | null;
};

export type StoragePageData = { items: StorageItem[]; total: number };

export const STORAGE_PAGE_LIMIT = 50;

export const STORAGE_TITLES: Record<StorageView, string> = {
  files: "云端文件",
  recycle: "回收",
  transfers: "获取记录",
};

export const STORAGE_STATES: Record<StorageView, Array<[string, string]>> = {
  files: [["candidate", "候选"], ["delivered", "已入库"], ["protected", "保护中"], ["recycled", "已回收"]],
  recycle: [
    ["protected", "保护中"],
    ["review", "待确认"],
    ["kept", "已保留"],
    ["restoring", "恢复中"],
    ["restored", "已恢复"],
    ["uncertain", "待核对结果"],
    ["legacy_unverified", "旧操作结果未核实"],
    ["recycled", "已回收"],
  ],
  // Batch status is transfer_job.state, not the provider state or receive phase.
  transfers: [
    ["pending", "等待处理"],
    ["submitting", "提交中"],
    ["transferring", "转存中"],
    ["completed", "已完成"],
    ["failed", "失败"],
    ["cancelled", "已取消"],
  ],
};

// Preserve an old bookmarked exact filter without presenting obsolete choices in a fresh list.
const legacyBatchFilters: Array<[string, string]> = [["unconfirmed", "待核对结果"], ["submitted", "已提交"]];

export function storageFilterOptions(view: StorageView, selected: string | null): Array<[string, string]> {
  const legacy = view === "transfers" ? legacyBatchFilters.find(([key]) => key === selected) : undefined;
  return legacy ? [...STORAGE_STATES[view], legacy] : STORAGE_STATES[view];
}

export const RECYCLE_GROUPS: Array<[string, string]> = [
  ["needs_decision", "需我处理"],
  ["protected", "受保护"],
  ["finished", "历史"],
];

export const OWNERSHIP_LABELS: Record<string, string> = {
  system: "系统管理",
  user: "个人文件",
  external: "外部管理",
};

export function ownershipLabel(ownership?: string): string {
  if (!ownership) return "";
  return OWNERSHIP_LABELS[ownership] || "归属待核对";
}

export function storageStateLabel(view: StorageView, state: string): string {
  if (view === "transfers") {
    const phases: Record<string, string> = { unknown_remote: "待核对结果", polling: "转存中", cleaned: "已完成", preparing: "准备中", ready: "已接收" };
    if (phases[state]) return phases[state];
  }
  return storageFilterOptions(view, state).find(([key]) => key === state)?.[1] ?? upgradeLabels[state] ?? state;
}

export function sidecarLabel(path: string): string | null {
  const name = path.split("/").at(-1) || "";
  if (/\.nfo$/i.test(name)) return "媒体信息附件";
  if (/\.url$/i.test(name)) return "链接附件";
  if (/\.(?:srt|vtt|ass|ssa)$/i.test(name)) return "字幕附件";
  if (/(?:^|[. _-])(?:sample|trailer|预告片|样片)(?:\s*[-_.]?\s*\d+)?\.(?:mkv|avi|mp4|mov|m4v|ts|webm)$/i.test(name)
      || /(?:^|[/\\])(?:sample|samples|trailers)(?:[/\\])/i.test(path)) return "示例或预告片";
  return /\.(?:jpg|jpeg|png|txt|torrent)$/i.test(name) ? "随附文件" : null;
}

export function isSidecarPath(path: string): boolean {
  return sidecarLabel(path) !== null;
}

export function canDecideRecycle(item: StorageItem, verb: RecycleDecision): boolean {
  return (
    Number.isSafeInteger(item.version) &&
    Number(item.version) > 0 &&
    (verb === "keep" ? item.canKeep : item.canRestore) === true
  );
}

export function formatStorageDisplayName(item: Pick<StorageItem, "path">): string {
  return item.path?.split("/").filter(Boolean).at(-1) || "批次未记录目录";
}

export function formatTransferBatchTitle(item: Pick<StorageItem, "path" | "work_title" | "single_season" | "single_episode">): string {
  const display = formatStorageDisplayName(item);
  if (item.work_title) {
    const ep = item.single_episode
      ? " · S" + String(item.single_season ?? 0).padStart(2, "0") + "E" + String(item.single_episode).padStart(2, "0")
      : "";
    return item.work_title + ep;
  }
  return /^[a-f0-9-]{32,36}$/i.test(display) || !item.path ? "获取批次" : display;
}

export function useStorageList(view: StorageView, options?: { entry?: string; enabled?: boolean }) {
  const { params, write } = useFilterNavigation();
  const rawOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(rawOffset) && rawOffset > 0 && rawOffset <= 100000 ? rawOffset : 0;
  const keyword = params.get("query") || "";
  const state = params.get("state") || "";
  const entry = options?.entry ?? "";
  const query = useDebouncedValue(keyword, 220);

  const queryKey = ["resource-storage", view, query, state, offset, entry] as const;
  const listQuery = useQuery<StoragePageData>({
    queryKey,
    retry: false,
    refetchOnReconnect: current => current.state.status !== "error",
    queryFn: async ({ signal }) => {
      const data = await api<StoragePageData>(
        "/api/v1/storage/resources?" +
          new URLSearchParams({
            view,
            query,
            state,
            offset: String(entry ? 0 : offset),
            limit: String(STORAGE_PAGE_LIMIT),
            ...(entry ? { entry } : {}),
          }),
        { signal },
      );
      // A proxy login page can be returned as 200. It is neither an empty list
      // nor a temporary read failure with a reusable previous result.
      if (!Array.isArray(data?.items) || !Number.isSafeInteger(data.total) || data.total < 0 ||
          !data.items.every(item => typeof item?.id === "string")) throw new Error("未能读取列表");
      return data;
    },
    enabled: (options?.enabled ?? true) && query === keyword,
  });

  const setFilter = (name: string, value: string, session?: symbol) => write(next => {
    if ((next.get(name) ?? "") === value) return;
    if (name !== "offset") next.delete("offset");
    if (value) next.set(name, value);
    else next.delete(name);
  }, session);

  const clearFilters = () => write(next => {
    for (const key of ["query", "state", "offset"]) next.delete(key);
  });

  return {
    clearFilters,
    queryKey,
    scopeReady: keyword === query,
    params,
    offset: entry ? 0 : offset,
    keyword,
    state,
    listQuery,
    items: listQuery.data?.items ?? [],
    setFilter,
  };
}

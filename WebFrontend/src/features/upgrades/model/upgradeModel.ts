import type { components } from "../../../generated/api";
import { createRequestId } from "../../../requestId";
import { upgradeLabels } from "../../../uiLabels";

export type Policy = components["schemas"]["Policy"];
export type Capabilities = { automaticAcquisition: boolean; automaticReplacement: boolean };
export type Asset = {
  id: string;
  versionId?: string;
  bindingVersion?: number | null;
  canBind?: boolean;
  canRevoke?: boolean;
  canRegisterVersion?: boolean;
  grantState?: "granted" | "revoked";
  grantScope?: "restore_only";
  bindingReason?: string;
  declaredOwnership?: "user" | "external" | null;
  hasReceipt?: boolean;
  path: string;
  identity: { kind: "movie" | "tv"; tmdb_id: number; season: number | null };
  ownership: string;
};
// Legacy APIs supplied a constant "system"/hasReceipt even for imported files.
 // No historical hint implies permission to replace a current file.
export function assetOwnershipLabel(asset: Asset): string {
  if(asset.grantState === "granted") return "恢复资格已登记";
  if(asset.grantState === "revoked") return "恢复授权已撤销";
  if (asset.canBind === true) {
    const known: Record<string, string> = {system: "系统管理", user: "个人文件", external: "外部管理"};
    if (known[asset.ownership]) return known[asset.ownership];
  }
  if (asset.declaredOwnership === "user") return "曾登记为个人文件 · 未核验";
  if (asset.declaredOwnership === "external") return "曾登记为外部文件 · 未核验";
  if (asset.canBind === undefined) return "归属未核验";
  return asset.hasReceipt ? "有交付回执 · 归属未核验" : "无可核验的交付回执";
}
export type RuleRow = { id: string; version: number; policy?: Policy; enabled: number };
export type FileSpecs = {
  resolution?: number | null;
  depth?: number | null;
  dynamic?: string | null;
  codec?: string | null;
  audio?: string | null;
};
export type Option = {
  fileId: string;
  path: string;
  size: number;
  specs: FileSpecs;
  reason: string;
  selectable: boolean;
  evidence?: string;
};
export type CurrentVersion = {
  path: string;
  specs: FileSpecs;
  size: number | null;
  ownership: string;
  evidence?: string;
};
export type Acquisition = {
  id: string;
  state: "authorized" | "observe_only" | "candidate" | "review" | "blocked" | "cancelled";
};
export type AcquisitionTicket = components["schemas"]["AcquisitionTicket"];
export type CatalogOption = {
  title: string;
  source: string;
  specs: FileSpecs;
  reason: string;
  resourceId?: string;
  canCheckFile?: boolean;
};
export type UpgradeItem = {
  id: string;
  asset_id: string;
  path: string;
  candidate: string | null;
  file_id: string;
  version_id: string;
  reason: string;
  state: string;
  stale: number;
  deliveries?: {
    committedAt: string;
    newVersion: string;
    isCurrent: number;
    oldFileState: string | null;
    oldOwnership: string | null;
    protectedUntil: string | null;
  }[];
  current?: CurrentVersion | null;
  options?: Option[];
  acquisitions?: Acquisition[];
  cancellablePlanVersion?: number | null;
};
export type Selection = { id: string; fileId: string; versionId: string; confirmOwned: boolean };
export type UpgradeRun = {
  id: string;
  version: number;
  writesEnabled: boolean;
  acquisitionEnabled?: boolean;
  trackInspectionEnabled?: boolean;
  policy: Policy;
  rule_id: string | null;
  items: UpgradeItem[];
  state: string;
  catalogReview?: { total: number; completedAt: string; needsReview: { id: string; title: string }[] } | null;
};

export const UPGRADE_API_BASE = "/api/v1/";

export const UPGRADE_TABS: Array<[string, string]> = [
  ["upgrade-rules", "长期规则"],
  ["upgrade-runs", "执行记录"],
  ["upgrade-assets", "手动洗版"],
];

export const LEGACY_STORAGE_VIEWS: Record<string, string> = {
  "cloud-files": "files",
  "recycle-entries": "recycle",
  transfers: "transfers",
};

export const ACQUISITION_COPY: Record<Acquisition["state"], string> = {
  authorized: "已授权获取，等待处理。原版保留。",
  observe_only: "正在核对原请求，不会再次提交。原版保留。",
  candidate: "已核对候选，原版未替换。",
  review: "文件已接收，分集证据待核对。原版未替换。",
  blocked: "文件或核对依据已变化，未提交获取。",
  cancelled: "已取消获取。",
};

export const liveAcquisition = (acquisition: Acquisition) =>
  acquisition.state === "authorized" || acquisition.state === "observe_only";

export const upgradeLabel = (value: string) => upgradeLabels[value] || "需关注";

export const workKey = (asset: Asset) => asset.identity.kind + "-" + asset.identity.tmdb_id;

export function workName(asset: Asset) {
  const parts = asset.path.split("/").filter(Boolean);
  const folders = parts.slice(0, -1).reverse();
  const workFolder =
    folders.find(s => /\{tmdb[-=]\d+\}/i.test(s)) ||
    folders.find(s => !/^(?:season[ ._-]*\d+|s\d+|特别篇|电视剧|剧集|电影|动漫|movies|tv)$/i.test(s));
  const name = (workFolder || parts.at(-1) || "").replace(/\s*\{tmdb[-=]\d+\}/gi, "").replace(/\.strm$/i, "").trim();
  return name || (asset.identity.kind === "movie" ? "电影" : "剧集") + " · TMDB " + asset.identity.tmdb_id;
}

export const upgradeCommand = (version = 0) => ({ version, operationId: createRequestId() });

export const describeEvidence = (source?: string) =>
  source === "inspected_tracks"
    ? "已核验视频轨道"
    : source === "conflicting_tracks"
      ? "轨道证据冲突，需重新核对"
      : "来自文件名，未核验视频轨道";

export const describeSize = (size: number | null) => (size ? `${(size / 1024 / 1024).toFixed(0)} MB` : "大小未知");

export const describeSpecs = (file: { specs: FileSpecs; size: number | null }) => {
  const spec = file.specs;
  const values = [
    spec.resolution ? `${spec.resolution}p` : null,
    spec.dynamic,
    spec.depth ? `${spec.depth} bit` : null,
    spec.codec,
    spec.audio,
  ].filter(Boolean);
  const size = describeSize(file.size);
  return [values.length ? values.join(" · ") : "文件名未提供规格", size].join(" · ");
};

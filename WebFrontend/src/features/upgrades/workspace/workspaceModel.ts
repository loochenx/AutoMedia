import type { components } from "../../../generated/api";
import { api } from "../../../api";

export const washTargets = {
  "4k_hdr10_hevc": "4K · HDR10 · HEVC",
  "1080p_sdr_hevc": "1080p · HEVC · SDR",
} as const;
export type Target = keyof typeof washTargets;
export type Scope = { scope: "season"; season: number } | { scope: "series" } | { scope: "movie" };
export type Work = { kind: "movie" | "tv"; tmdbId: number };
type Command = components["schemas"]["WashWorkspaceRequest"];
export type Source = components["schemas"]["WashSource"];
export type ReadRequest = Command & Work & Scope & { mode: NonNullable<Command["mode"]> };
// W1 is read-only. A recommendation is not a frozen execution token.
export type WorkspaceFacts = Omit<components["schemas"]["WashWorkspace"],"planHash"> & {planHash?: components["schemas"]["WashWorkspace"]["planHash"]};
export async function readWorkspace(request: ReadRequest, signal?: AbortSignal): Promise<WorkspaceFacts> {
  const facts = await api<WorkspaceFacts>("/api/v1/wash/workspace", { method: "POST", body: JSON.stringify(request), signal });
  if (facts.kind !== request.kind || facts.tmdbId !== request.tmdbId || facts.scope !== request.scope ||
      (facts.season ?? null) !== (request.scope === "season" ? request.season : null) ||
      (facts.goal ?? null) !== (request.goal ?? null) || facts.mode !== request.mode) {
    throw new Error("换版范围已变化，请重新查看");
  }
  return facts;
}
export const validSeason = (value: number | null | undefined): value is number =>
  value != null && Number.isSafeInteger(value) && value >= 0 && value <= 9999;

export function scopeFromLocation(kind: Work["kind"], raw: string | null, defaultSeason?: number | null): Scope | null {
  if (kind === "movie") return { scope: "movie" };
  if (raw === "all") return { scope: "series" };
  if (raw !== null && !/^(0|[1-9]\d*)$/.test(raw)) return null;
  const season = raw === null ? defaultSeason : Number(raw);
  return validSeason(season) ? { scope: "season", season } : null;
}
export function washReturnParams(origin?: URLSearchParams) {
  const params = new URLSearchParams();
  for (const key of ["query", "kind", "libraryId", "status", "washPreview"]) {
    const value = origin?.get(key);
    if (value) params.set(key, value);
  }
  return params;
}
export function washWorkspaceHref(mediaId: string, season?: number | null, origin?: URLSearchParams, stableManual = false) {
  const params = washReturnParams(origin);
  if (stableManual) params.set("flow", "manual");
  if (validSeason(season)) params.set("season", String(season));
  return "/library/" + encodeURIComponent(mediaId) + "/wash" + (params.size ? "?" + params : "");
}
export const scopeLabel = (season: number) => season === 0 ? "特别篇" : "第" + season + "季";
export const bytesLabel = (bytes: number) => {
  if (!Number.isSafeInteger(bytes) || bytes < 0) return "未知";
  if (!bytes) return "0 GB";
  if (bytes < 1e6) return "<1 MB";
  const unit = bytes >= 1e9 ? "GB" : "MB";
  return "约 " + Number((bytes / (unit === "GB" ? 1e9 : 1e6)).toFixed(1)) + " " + unit;
};
export function episodeLabel(key: string, scope: Scope["scope"]) {
  if (key === "movie") return "本片";
  const match = /^S(\d+)E(\d+)$/.exec(key);
  if (!match) return key;
  return (scope === "series" ? scopeLabel(Number(match[1])) + " · " : "") + "第" + Number(match[2]) + "集";
}

export function originalSpecsUnavailable(facts:WorkspaceFacts){
  return facts.inventory.present>0&&facts.inventory.unverified>=facts.inventory.present;
}
// An unavailable or reserved installed member is not a missing episode and
// cannot become eligible just because a new source is found.
type RetainedMember=NonNullable<WorkspaceFacts["plan"]["retainedMembers"]>[number];
export function retainedMembers(facts:WorkspaceFacts):readonly RetainedMember[]{
  return Array.isArray(facts.plan.retainedMembers)?facts.plan.retainedMembers:[];
}
const ineligibleRetained=new Set<RetainedMember["reason"]>(["inventory_unknown","specs_unverified","ownership_unverified","active_batch",
  "original_request_unconfirmed","original_receipt_unconfirmed","goal_met","quality_protected"]);
export function allRetainedIneligible(facts:WorkspaceFacts){
  const rows=retainedMembers(facts);
  return facts.inventory.present>0&&Array.isArray(facts.plan.episodeKeys)&&facts.plan.episodeKeys.length===0&&rows.length===facts.inventory.present&&
    rows.every(row=>ineligibleRetained.has(row.reason));
}
export function emptyWashPlanLabel(facts:WorkspaceFacts){
  if(facts.plan.unavailableReason==="inventory_unavailable")return "库存未核实，原版不变。";
  const rows=retainedMembers(facts);
  if(allRetainedIneligible(facts)){
    if(rows.every(row=>["original_request_unconfirmed","original_receipt_unconfirmed","active_batch"].includes(row.reason)))
      return rows.some(row=>["original_request_unconfirmed","original_receipt_unconfirmed"].includes(row.reason))?
        "原操作结果未核实，暂不能再次换版。":"已有未完成的换版，暂不能重复处理。";
    if(rows.every(row=>row.reason==="goal_met"))return "现有版本已符合目标。";
    if(rows.every(row=>row.reason==="quality_protected"))return "现有版本保留，避免降级。";
  }
  if(originalSpecsUnavailable(facts))return "原版规格未核实，暂不能比较。";
  if(allRetainedIneligible(facts))return "当前版本暂不能换版。";
  if(facts.inventory.unverified>0)return "已核实版本暂无可换资源，原版不变。";
  return "暂无可换资源，原版不变。";
}

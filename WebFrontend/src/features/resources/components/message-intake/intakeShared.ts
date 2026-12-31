import { useQuery } from "@tanstack/react-query";
import { api } from "../../../../api";
import type {
  MessageLinkMatch as LinkMatch,
  MessageLinkRow as LinkRow,
  MessagePreviewResponse as Preview,
} from "../../../../types";
import { episodeCode } from "../../../../uiLabels";
import { scopeMatches } from "../../model/messageTorrent";

export type PickableSubscription = {
  id: string;
  title: string;
  kind?: string | null;
  season?: number | null;
  missingCount?: number | null;
};

export type IntakeAction = "scan_share" | "transfer_share" | "offline_download";

export const ACTION_LABEL: Record<IntakeAction, string> = {
  scan_share: "扫描分享",
  transfer_share: "转存文件",
  offline_download: "离线下载",
};

export const METADATA_LIMIT = 256 * 1024;

export type ArchiveGrant = { sourceHost: string; subscriptionId: string; taskId: string };
export type AttachedTorrent = { url: string; fingerprint: string } & (
  | { data: string; archive?: never }
  | { archive: ArchiveGrant; data?: never }
);
export type PreviewEnvelope = Preview & { archiveProof?: { sourceHost: string } | null };
export type TargetChoices = Record<string, string[]>;
export type BatchScan = { subscriptionId: string; jobId: string };

export const intakeKey = (row: number, subscriptionId: string) => `${row}:${subscriptionId}`;

export function intakeAction(row: LinkRow, match: LinkMatch): IntakeAction {
  return row.transferType !== "share" ? "offline_download" : match.kind === "movie" && !row.scanRequired ? "transfer_share" : "scan_share";
}

export function verifiedScope(scope: LinkRow["torrentScope"]): scope is NonNullable<LinkRow["torrentScope"]> {
  return (
    !!scope &&
    /^[0-9a-f]{64}$/i.test(scope.fingerprint) &&
    /^[0-9a-f]{40}$/i.test(scope.infoHash) &&
    !!scope.mainPath?.trim() &&
    Number.isSafeInteger(scope.fileCount) &&
    scope.fileCount > 0 &&
    Number.isSafeInteger(scope.mainSize) &&
    scope.mainSize > 0 &&
    Number.isSafeInteger(scope.totalBytes) &&
    scope.totalBytes >= scope.mainSize
  );
}

// No archive request is issued by the browser. The server binds the registered
// manifest to the selection again on commit. A registered manifest never leaves the server.
export function archiveAttachment(
  data: Preview,
  proof: PreviewEnvelope["archiveProof"],
  picked: Set<string>,
): AttachedTorrent | null {
  if (!proof || picked.size !== 1 || data.subscriptionCount !== 1 || data.linkCount !== 1 || data.rows.length !== 1) return null;
  const host = proof.sourceHost;
  if (
    typeof host !== "string" ||
    !host.length ||
    host.length > 253 ||
    !host.split(".").every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label))
  ) {
    return null;
  }
  const row = data.rows[0];
  const match = row.matches[0];
  const scope = row.torrentScope;
  if (
    row.issue ||
    row.state !== "matched" ||
    row.transferType !== "magnet" ||
    !/^magnet:\?/i.test(row.url) ||
    !verifiedScope(scope) ||
    !scopeMatches(row.url, scope) ||
    row.matches.length !== 1 ||
    match.kind !== "tv" ||
    match.titleAgrees !== true ||
    !picked.has(match.subscriptionId) ||
    match.fills.length !== 1 ||
    !match.fills[0].taskId
  ) {
    return null;
  }
  return {
    url: row.url,
    fingerprint: scope.fingerprint,
    archive: { sourceHost: host, subscriptionId: match.subscriptionId, taskId: match.fills[0].taskId },
  };
}

export function needsTorrent(row: LinkRow) {
  return row.transferType === "magnet" && row.issue === "torrent_metadata_required";
}

export function readTorrent(file: File): Promise<string> {
  if (!/\.torrent$/i.test(file.name) || !file.size || file.size > METADATA_LIMIT) {
    throw new Error("请选择不超过 256 KiB 的非空 .torrent 文件。");
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result.split(",")[1] : "";
      if (result) resolve(result);
      else reject(new Error("未读到种子文件，请重新选择。"));
    };
    reader.onerror = reader.onabort = () => reject(new Error("种子文件读取失败，请重新选择。"));
    reader.readAsDataURL(file);
  });
}

export function pickedLinks(preview: Preview | null, checked: Record<string, boolean>, targets: TargetChoices = {}) {
  return (preview?.rows || []).flatMap((row, index) =>
    row.matches.flatMap(match => {
      const id = intakeKey(index, match.subscriptionId);
      const action = intakeAction(row, match);
      const fills = (match.fills || []).filter(fill => !targets[id] || targets[id].includes(fill.taskId));
      return checked[id] ? [{ id, row, match, action, fills }] : [];
    }),
  );
}

export function linkTail(url: string): string {
  const share = /\/s\/([^?#/]+)/.exec(url);
  if (share) return share[1];
  const filename = /^ed2k:\/\/\|file\|([^|]+)\|/i.exec(url)?.[1] || /[?&]dn=([^&]+)/i.exec(url)?.[1];
  if (filename) {
    try {
      return decodeURIComponent(filename);
    } catch {
      return filename;
    }
  }
  const hash = /btih:([A-Za-z0-9]+)/i.exec(url);
  return hash ? hash[1].slice(0, 12) : url.slice(0, 24);
}

export function seasonLabel(season?: number | null) {
  return season == null ? "整剧" : season === 0 ? "特别篇" : `第 ${season} 季`;
}

export function pickLabel(item: PickableSubscription): string {
  return item.kind === "movie" ? `比对 ${item.title}` : `比对 ${item.title} ${seasonLabel(item.season)}`;
}

export function gapLabel(item: PickableSubscription): string {
  const missing = Number(item.missingCount || 0);
  if (item.kind === "movie") return missing > 0 ? "待收" : "已入库";
  return missing > 0 ? `还缺 ${missing} 集` : "不缺集";
}

export function fillsLabel(row: LinkRow, match: LinkMatch): string {
  if (row.transferType === "share" && match.kind !== "movie") {
    return `先扫描目录，再从还缺的 ${match.fills.length} 集里挑`;
  }
  if (match.kind === "movie") return "整条收下";
  return match.fills.map(fill => episodeCode(fill.season, fill.episode)).join("、");
}

export function encodeBatchScan(scan: BatchScan) {
  return `${scan.subscriptionId},${scan.jobId}`;
}

export function readBatchScans(params: URLSearchParams): BatchScan[] {
  return [...new Set(params.getAll("batchScan"))].flatMap(entry => {
    const [subscriptionId, jobId, extra] = entry.split(",");
    return subscriptionId && jobId && !extra ? [{ subscriptionId, jobId }] : [];
  });
}

export function useIntakeSubscriptions(enabled = true) {
  return useQuery({
    queryKey: ["subscriptions", "message-intake"],
    queryFn: ({ signal }) => api<PickableSubscription[]>("/api/v1/subscriptions", { signal }),
    enabled,
  });
}

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, trackVerifiedReviewJob } from "../../api";
import { useFileReviewSession } from "../auth/AuthContext";
import type { JobDetail, SessionStatus } from "../../types";
import { mediaReceiptId, type FileReviewKind } from "./fileReviewReceipt";

export type FileCoordinate = { subscriptionId: string; season: number; episode: number };
export type ScopedFileReceipt = FileCoordinate & { kind: FileReviewKind; source: string; jobId: string; scope: string };
const prefix = "automedia.file-review.v1.";
const kinds = ["confirmed", "adopted", "replaced", "pack_replaced", "pack_reused"];
const operations = ["confirm-file", "adopt-existing", "replace-source"];

// A click must first acquire persistent protection, before any POST. An
// unreadable or malformed record is conservative, not permission to retry.
const storageKey = (scope: string, taskId: string) => prefix + scope + "." + taskId;
type Lock = { requestId: string; operation: string; accepted?: true };
function storedLock(scope: string | null, taskId: string): Lock | "unavailable" | null {
  if (!scope || !/^[a-f0-9]{64}$/.test(scope) || !mediaReceiptId("media:" + taskId)) return "unavailable";
  try {
    const raw = localStorage.getItem(storageKey(scope, taskId));
    if (raw === null) return null;
    const value: unknown = JSON.parse(raw);
    if (value && typeof value === "object" && "requestId" in value && typeof value.requestId === "string" &&
        /^[a-f0-9-]{36}$/.test(value.requestId) && "operation" in value && typeof value.operation === "string" &&
        operations.includes(value.operation)) return { requestId: value.requestId, operation: value.operation, ...("accepted" in value && value.accepted === true ? {accepted:true as const} : {}) };
  } catch { /* storage blocked or invalid; never dispatch */ }
  return "unavailable";
}

export function reserveFileReview(scope: string | null, taskId: string, operation: string, requestId: string) {
  if (!scope || storedLock(scope, taskId) !== null || !operations.includes(operation)) return false;
  const key = storageKey(scope, taskId);
  try {
    localStorage.setItem(key, JSON.stringify({ requestId, operation }));
    const current = storedLock(scope, taskId);
    if (current === "unavailable" || !current || current.requestId !== requestId || current.operation !== operation) return false;
    window.dispatchEvent(new Event("automedia:file-review-state"));
    return true;
  } catch { return false; }
}

// Called only after validated backend refusal of this exact invocation.
export function releaseFileReview(scope: string, taskId: string, operation: string, requestId: string) {
  const lock = storedLock(scope, taskId);
  if (!lock || lock === "unavailable" || lock.operation !== operation || lock.requestId !== requestId) return;
  try {
    localStorage.removeItem(storageKey(scope, taskId));
    window.dispatchEvent(new Event("automedia:file-review-state"));
  } catch { /* still protected */ }
}

export function markFileReviewAccepted(scope: string, taskId: string, operation: string, requestId: string) {
  const lock = storedLock(scope, taskId);
  if (!lock || lock === "unavailable" || lock.requestId !== requestId || lock.operation !== operation) return;
  try {
    localStorage.setItem(storageKey(scope, taskId), JSON.stringify({...lock, accepted:true}));
    window.dispatchEvent(new Event("automedia:file-review-state"));
  } catch { /* original pending protection remains */ }
}

export function useFileReviewLock(taskId: string) {
  const scope = useFileReviewSession();
  const [, changed] = useState(0);
  useEffect(() => {
    const change = () => changed(value => value + 1);
    const storageChanged = (event: StorageEvent) => { if (!event.key || event.key === (scope && storageKey(scope, taskId))) change(); };
    window.addEventListener("storage", storageChanged);
    window.addEventListener("automedia:file-review-state", change);
    return () => {
      window.removeEventListener("storage", storageChanged);
      window.removeEventListener("automedia:file-review-state", change);
    };
  }, [scope, taskId]);
  const record = storedLock(scope, taskId);
  return { scope, blocked: record !== null, unavailable: record === "unavailable", recorded: Boolean(record && record !== "unavailable" && record.accepted) };
}

export function matchingReceipt(raw: unknown, scope: string | null): ScopedFileReceipt | null {
  if (!scope || !raw || typeof raw !== "object") return null;
  const item = raw as Partial<ScopedFileReceipt>;
  if (item.scope !== scope || !mediaReceiptId(item.source) || !mediaReceiptId(item.jobId) ||
      typeof item.kind !== "string" || !kinds.includes(item.kind) ||
      typeof item.subscriptionId !== "string" || !/^[a-zA-Z0-9_-]{1,128}$/.test(item.subscriptionId) ||
      !Number.isSafeInteger(item.season) || item.season! < 0 || !Number.isSafeInteger(item.episode) || item.episode! < 0 ||
      (["replaced", "pack_replaced", "pack_reused"].includes(item.kind)) !== (item.jobId !== item.source)) return null;
  return item as ScopedFileReceipt;
}

// A result becomes eligible for tracking only from this live accepted click,
// not a restorable browser state. Memory-only candidates expire; no job ID
// reaches the tracker before authorized source/target and session reads.
const waitingToTrack = new Map<string, number>();
const trackKey = (receipt: ScopedFileReceipt) => JSON.stringify([receipt.scope, receipt.source, receipt.jobId,
  receipt.subscriptionId, receipt.season, receipt.episode, receipt.kind]);

export function rememberUnverifiedReviewForTracking(receipt: ScopedFileReceipt) {
  if (!matchingReceipt(receipt, receipt.scope)) return;
  const now = Date.now();
  for (const [key, deadline] of waitingToTrack) if (deadline < now || waitingToTrack.size >= 50) waitingToTrack.delete(key);
  waitingToTrack.set(trackKey(receipt), now + 15 * 60_000);
}

function trackIfPending(receipt: ScopedFileReceipt) {
  const key = trackKey(receipt);
  const deadline = waitingToTrack.get(key);
  if (!deadline || deadline < Date.now()) { waitingToTrack.delete(key); return; }
  if (trackVerifiedReviewJob(receipt.jobId, receipt.scope)) waitingToTrack.delete(key);
}

function sameCoordinate(job: JobDetail, id: string, receipt: FileCoordinate): boolean {
  return job?.kind === "media_pipeline" && job.id === id && job.domainTaskId === id.slice(6) &&
    job.subscriptionId === receipt.subscriptionId && job.season === receipt.season && job.episode === receipt.episode;
}

// A saved browser entry is not an authorization check. Require fresh reads of
// both exact jobs in the current authenticated session, including the replacement
// relationship. A failed read exposes neither remembered labels nor links.
export function useVerifiedFileReceipt(raw: unknown) {
  const scope = useFileReviewSession();
  const receipt = matchingReceipt(raw, scope);
  const proof = useQuery({
    queryKey: ["file-review-proof", scope, receipt?.source, receipt?.jobId, receipt?.subscriptionId, receipt?.season, receipt?.episode],
    enabled: receipt !== null,
    retry: false,
    refetchOnMount: "always",
    staleTime: 0,
    queryFn: async ({ signal }) => {
      if (!receipt) return false;
      const currentSession = async () => {
        const session = await api<SessionStatus>("/api/v1/auth/session", { signal, cache: "no-store" });
        const valid = session?.authenticated === true && session.fileReviewScope === scope;
        if (!valid && !signal.aborted) window.dispatchEvent(new Event("automedia:refresh-session"));
        return valid;
      };
      if (!await currentSession()) return false;
      const get = (id: string) => api<JobDetail>("/api/v1/jobs/" + encodeURIComponent(id), { signal });
      const source = await get(receipt.source);
      if (!sameCoordinate(source, receipt.source, receipt)) return false;
      if (receipt.source !== receipt.jobId) {
        const target = await get(receipt.jobId);
        if (!sameCoordinate(target, receipt.jobId, receipt) || !Array.isArray(target.relatedTasks) ||
            !target.relatedTasks.some(row => row.id === receipt.source && row.relation === "original_transfer" && row.type === "media_pipeline")) return false;
      }
      if (!await currentSession() || signal.aborted) return false;
      trackIfPending(receipt);
      return true;
    },
  });
  const verified = receipt && proof.isFetchedAfterMount && proof.isSuccess && !proof.isFetching && proof.data === true ? receipt : null;
  return { receipt, verified, reading: receipt !== null && (!proof.isFetchedAfterMount || proof.isFetching), error: proof.error, retry: proof.refetch };
}

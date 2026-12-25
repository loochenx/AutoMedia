import { exactRowAnchor } from "../../shared/components/posterReturn";
import { gapListUrl } from "../../shared/lib/detailNav";
import { jobDetailUrl } from "./presentation";

const record = (value: unknown): Record<string, unknown> =>
  typeof value === "object" && value !== null ? value as Record<string, unknown> : {};
const safeId = (v: unknown): v is string => typeof v === "string" && /^[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*$/.test(v) && v.length <= 200;
const jobId = (v: unknown): v is string => safeId(v) && !["inbox", "queue", "follow", "decisions"].includes(v.toLowerCase());
const short = (v: unknown): v is string => typeof v === "string" && v.length <= 4096;

function queueState(value: unknown) {
  const s = record(value);
  if (s.jobListPath !== "/jobs" && s.jobListPath !== "/jobs/inbox" && s.jobListPath !== "/jobs/queue") return {};
  const params = new URLSearchParams();
  for (const [k, v] of new URLSearchParams(short(s.jobSearch) ? s.jobSearch : "")) {
    if (["state","history","function","attention","scope","after"].includes(k) && v.length <= 256
      || k === "view" && v === "reviews") params.set(k, v);
  }
  const url = s.jobListPath + (params.size ? "?" + params : "");
  const a = record(s.rowAnchor);
  const row = typeof a.id === "string" && typeof a.top === "number" && typeof a.pages === "number"
    && a.url === url && safeId(a.id) ? exactRowAnchor({id:a.id, url, top:a.top, pages:a.pages}, url) : undefined;
  return {jobListPath:s.jobListPath, jobSearch:params.toString(), rowAnchor:row,
    posterReturnKey: typeof s.posterReturnKey === "string" && /^[\w-]{1,80}$/.test(s.posterReturnKey) ? s.posterReturnKey : undefined};
}

// A read-only hop is bound to one job, subscription and episode in this
// history entry. Never carry an arbitrary URL, decision or submission state.
export function jobSubscriptionVisit(id: string, sub: string, episode: string | null, state: unknown, search: string) {
  const s = record(state);
  if (!jobId(id) || !safeId(sub) || s.decision) return undefined;
  if (s.subscriptionBack) {
    // Subscribe → episode task → same subscription is a return to its existing
    // page, not a fresh task origin. Carry only the validated original hop.
    const parent = readJobSubscriptionVisit(s.subscriptionParentState, sub, episode);
    if (!parent) return undefined;
    const original = record(record(s.subscriptionParentState).jobSubscriptionVisit);
    return {jobSubscriptionVisit:{id:original.id, sub, episode, queue:queueState(parent.state), gap:parent.state.gapSearch}};
  }
  const gap = new URLSearchParams(search).get("gapOrigin") ?? s.gapSearch;
  return {jobSubscriptionVisit:{id, sub, episode, queue:queueState(s), gap:short(gap) ? gap : undefined}};
}

export function readJobSubscriptionVisit(state: unknown, subscriptionId: string, episode: string | null) {
  const v = record(record(state).jobSubscriptionVisit);
  if (!jobId(v.id) || !safeId(v.sub) || v.sub !== subscriptionId || v.episode !== episode
    || episode !== null && !/^\d{1,6}x\d{1,6}$/.test(episode)) return undefined;
  const gap = short(v.gap) ? gapListUrl(new URLSearchParams(v.gap)).split("?")[1] || "" : undefined;
  return {to:jobDetailUrl(v.id), state:{...queueState(v.queue), gapSearch:gap, focusJobSubscription:v.id}};
}

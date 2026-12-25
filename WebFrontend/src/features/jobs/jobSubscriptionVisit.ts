import { exactRowAnchor } from "../../shared/components/posterReturn";
import { gapListUrl } from "../../shared/lib/detailNav";
import { jobDetailUrl } from "./presentation";

const record = (value: unknown): Record<string, unknown> =>
  typeof value === "object" && value !== null ? value as Record<string, unknown> : {};
const safeId = (v: unknown): v is string => typeof v === "string" && /^[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*$/.test(v) && v.length <= 256;
const jobId = (v: unknown): v is string => safeId(v) && !["inbox", "queue", "follow", "decisions"].includes(v.toLowerCase());
const short = (v: unknown): v is string => typeof v === "string" && v.length <= 4096;
const posterKey = (key: unknown) => typeof key === "string" && /^[\w-]{1,80}$/.test(key) ? key : undefined;
function anchor(value: unknown, url: string) {
  const a = record(value);
  return safeId(a.id) && typeof a.top === "number" && typeof a.pages === "number" && a.url === url
    ? exactRowAnchor({id:a.id, url, top:a.top, pages:a.pages}, url) : undefined;
}

function queueFilters(search: unknown) {
  const params = new URLSearchParams();
  for (const [k, v] of new URLSearchParams(short(search) ? search : "")) {
    if ((["state","history","function","attention","scope","after"].includes(k) && v.length <= 768)
      || (k === "view" && v === "reviews")) params.set(k, v);
  }
  return params;
}
function queueState(value: unknown) {
  const s = record(value);
  if (s.jobListPath !== "/jobs" && s.jobListPath !== "/jobs/inbox" && s.jobListPath !== "/jobs/queue") return {};
  const params = queueFilters(s.jobSearch);
  const url = s.jobListPath + (params.size ? "?" + params : "");
  return {jobListPath:s.jobListPath, jobSearch:params.toString(), rowAnchor:anchor(s.rowAnchor, url), posterReturnKey:posterKey(s.posterReturnKey)};
}

// Restore an inbox row, not its permission to act, previous modal or mutation.
export function readInboxReturn(value: unknown, id: string) {
  const s = record(value);
  if (s.originId !== id || !jobId(id) || (s.inboxPath !== "/jobs/inbox" && s.inboxPath !== "/jobs")
    || (s.scope !== "resources" && s.scope !== "all")) return undefined;
  const p = queueFilters(s.search);
  if (s.inboxPath === "/jobs") p.set("state","attention");
  if (s.scope === "resources") p.set("scope","resources");
  if (typeof s.previousCursor === "string" && s.previousCursor.length <= 768 && s.previousCursor) p.set("after",s.previousCursor);
  return {inboxPath:s.inboxPath, scope:s.scope, search:p.toString(), originId:id};
}

function gapState(value: unknown, sub: string, episode: string | null, id: string) {
  const s = record(value);
  if (!short(s.gapSearch)) return {};
  const filters = new URLSearchParams(s.gapSearch);
  const [season, number] = episode?.split("x") ?? [];
  if ((filters.has("subscriptionId") && filters.get("subscriptionId") !== sub) ||
      (filters.has("season") && filters.get("season") !== season) ||
      (filters.has("episode") && filters.get("episode") !== number)) return {};
  const url = gapListUrl(filters);
  const row = anchor(s.rowAnchor,url);
  const item = sub + ":" + episode?.replace("x",":");
  const exact = row && (row.id === item || (id.startsWith("media:") && row.id === "record:"+item+":"+id.slice(6)));
  return {gapSearch:url.split("?")[1] || "", posterReturnKey:posterKey(s.posterReturnKey), rowAnchor: exact ? row : undefined};
}

// Subscription → task → subscription is an existing visit, not a new parent.
// Reconstruct the same subscription's read-only filters. Never replay a URL.
function parentQuery(raw: unknown, sub: string, episode: string | null) {
  if (!safeId(sub) || !short(raw) || raw.includes("#") || raw.includes("\\")) return undefined;
  const [path, ...query] = raw.split("?");
  if (path !== "/subscriptions/"+encodeURIComponent(sub)) return undefined;
  const orig=new URLSearchParams(query.join("?"));
  if (orig.has("episode") && orig.get("episode") !== episode) return undefined;
  return orig;
}
export function subscriptionReadHref(raw: unknown, sub: string, episode: string | null, fallback: string) {
  const orig = parentQuery(raw, sub, episode);
  if (!orig) return fallback;
  const dest=new URL(fallback,"https://local.invalid");
  for(const [key,val] of orig) {
    if (val.length > 1024) continue;
    if (key === "gapOrigin") dest.searchParams.set(key,gapListUrl(new URLSearchParams(val)).split("?")[1] || "");
    else if (key === "fromLibrary" ? safeId(val) : ["fromArchived","library_query","library_kind","library_libraryId","library_status",
      "discover","q","kind","gaps","status","cursor","ep"].includes(key)) dest.searchParams.set(key,val);
  }
  return dest.pathname+dest.search;
}

export function jobSubscriptionVisit(id: string, sub: string, episode: string | null, state: unknown, search: string) {
  const s = record(state);
  if (!jobId(id) || !safeId(sub)) return undefined;
  if (s.subscriptionBack) {
    if (!parentQuery(s.subscriptionBack,sub,episode)) return undefined;
    const parent = record(s.subscriptionParentState);
    const old = record(parent.jobSubscriptionVisit);
    const existing = readJobSubscriptionVisit(parent, sub, episode);
    if (existing && jobId(old.id)) return {jobSubscriptionVisit:{id:old.id,sub,episode,
      queue:queueState(existing.state),gap:gapState(existing.state,sub,episode,old.id),inbox:existing.state.inboxReturn}};
    // The original subscription may belong to a poster list or a specific gap row.
    const fallback = "/subscriptions/"+encodeURIComponent(sub)+(episode?"?episode="+encodeURIComponent(episode):"");
    const href = subscriptionReadHref(s.subscriptionBack,sub,episode,fallback);
    const gap = new URL(href,"https://local.invalid").searchParams.get("gapOrigin");
    const data = gap === null ? {} : gapState({...parent, gapSearch:gap},sub,episode,id);
    return {posterReturnKey:posterKey(parent.posterReturnKey), ...data};
  }
  const gap = new URLSearchParams(search).get("gapOrigin") ?? s.gapSearch;
  const d = record(s.decision);
  const inbox = readInboxReturn(s.inboxReturn ?? {...d,search:s.jobSearch,previousCursor:d.previousCursor ?? d.pageCursor}, id);
  return {jobSubscriptionVisit:{id, sub, episode, queue:queueState(s), gap:gapState({...s,gapSearch:gap},sub,episode,id), inbox}};
}

export function readJobSubscriptionVisit(state: unknown, subscriptionId: string, episode: string | null) {
  const v = record(record(state).jobSubscriptionVisit);
  if (!jobId(v.id) || !safeId(v.sub) || v.sub !== subscriptionId || v.episode !== episode
    || episode !== null && !/^\d{1,6}x\d{1,6}$/.test(episode)) return undefined;
  const inbox=readInboxReturn(v.inbox,v.id);
  return {to:jobDetailUrl(v.id), state:{...queueState(v.queue), ...gapState(v.gap,v.sub,episode,v.id), inboxReturn:inbox,focusJobSubscription:v.id}};
}

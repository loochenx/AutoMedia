import type { QueryClient } from "@tanstack/react-query";
import { ApiError, timedApi } from "../../api";
import { createRequestId } from "../../requestId";
import type { components } from "../../generated/api";

type Work = components["schemas"]["EpisodeWork"];
type Accepted = components["schemas"]["GapJob"];

export function episodeWorkActive(work?: Work | null) {
  return !!work && ["queued", "running", "waiting_retry"].includes(work.state);
}

// Old servers emitted this aggregate text on every member of the batch.
// Never let it impersonate a live per-episode decision during a rolling update.
export function channelSearchHistory(work?: Work | null) {
  return work?.kind === "search" && work.state === "succeeded"
    && (work.resultScope === "channels" || work.result === "检索到资源，待核对匹配");
}

export function episodeWorkLabel(work: Work) {
  if (channelSearchHistory(work)) return "检索渠道有返回，未核实到具体分集";
  if (work.result) return work.result;
  const verb = work.kind === "review" ? "核查原转存" : "补搜";
  switch (work.state) {
    case "queued": return `${verb}已排队`;
    case "running": return work.kind === "review" ? "正在核查原转存" : "正在查找资源";
    case "waiting_retry": return `${verb}等待重试`;
    case "succeeded": return `${verb}已结束`;
    case "failed": return `${verb}未完成`;
    case "cancelled": return `${verb}已取消`;
    default: return `${verb}待处理`;
  }
}

export function refreshEpisodeViews(client: QueryClient) {
  return Promise.all([["subscriptions"], ["jobs"], ["job"], ["job-summary"]]
    .map(queryKey => client.invalidateQueries({ queryKey })));
}

const pendingRequests = new Map<string, string>();

function keyFor(ids: string[], deep: boolean) {
  return `automedia.gap-request.${deep ? "deep" : "normal"}.${[...ids].sort().join(",")}`;
}
function pendingRequest(key: string) {
  try { return window.sessionStorage.getItem(key) ?? pendingRequests.get(key); }
  catch { return pendingRequests.get(key); }
}
function setRequest(key: string, value: string | null) {
  if (value) pendingRequests.set(key, value); else pendingRequests.delete(key);
  try {
    if (value) window.sessionStorage.setItem(key, value);
    else window.sessionStorage.removeItem(key);
  } catch { /* The in-memory key still protects this page. */ }
}

export async function checkEpisodeSearch(ids: string[], deep = false): Promise<Accepted | null> {
  const key = keyFor(ids, deep);
  const id = pendingRequest(key);
  if (!id) return null;
  try {
    const result = await timedApi<Accepted>(`/api/v1/subscriptions/gaps/refresh/${encodeURIComponent(id)}`);
    setRequest(key, null);
    return result;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

export async function queueEpisodeSearch(ids: string[], deep = false): Promise<Accepted> {
  if (!ids.length) throw new Error("没有可补搜的分集");
  const key = keyFor(ids, deep);
  const requestId = pendingRequest(key) ?? createRequestId();
  setRequest(key, requestId);
  try {
    const result = await timedApi<Accepted>("/api/v1/subscriptions/gaps/refresh", {
      method: "POST", body: JSON.stringify({ taskIds: ids, deep, requestId }),
    });
    setRequest(key, null);
    return result;
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408) {
      setRequest(key, null);
      throw error;
    }
    const confirmed = await checkEpisodeSearch(ids, deep).catch(() => null);
    if (confirmed) return confirmed;
    throw new Error("暂未确认补搜是否已接单，重新提交会沿用原请求，不会重复登记。", { cause: error });
  }
}

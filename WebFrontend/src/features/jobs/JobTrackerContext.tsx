import { Button } from "@/components/ui/button";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { configureApi, post, timedApi } from "../../api";
import { ActionNotice, Empty, Loading, useConfirm } from "../../shared/ui";
import type { AsyncJobResponse, JobSummary } from "../../types";
import { currentJobStage, episodeReviewAction, jobRetryLabel, requestJobRetry, subscriptionUrl, taskStateLabel } from "./presentation";
import { transferWatchLabel, stateLabel as localizedStateLabel } from "../../uiLabels";
import { useAuth } from "../auth/AuthContext";
import { useActionFeedback } from "../../hooks";
import { readStored, writeStored } from "../../storage";

const STORAGE_KEY = "automedia.activeJobs.v1";
const JobFollowContext = createContext<{count: number; summary: string; content: ReactNode}>({
  count: 0, summary: "", content: null,
});

export function useJobFollow() {
  return useContext(JobFollowContext);
}
const MAX_AGE = 24 * 60 * 60 * 1000;

function completionKeys(jobs: JobSummary[]) {
  const keys = new Set(["jobs", "job", "job-summary", "dashboard", "notifications"]);
  for (const job of jobs) {
    if (job.kind === "episode_identity_sync") ["episode-work", "episode-native", "resource-episode-resolution", "subscription"].forEach(key=>keys.add(key));
    if (job.kind === "temp_import_group_action") ["temp-import-groups", "temp-import-group", "temp-import-run", "temp-import-latest", "library", "library-item", "subscriptions", "subscription", "asset-inventory", "transfer-files", "candidates"].forEach(key=>keys.add(key));
    if (job.kind === "episode_gap_review") keys.add("transfer-files");
    if (job.kind === "episode_gap_search" || job.kind === "resource_feed_sync") {
      ["subscriptions", "resources", "external-sources", "resource-stats"].forEach(key => keys.add(key));
    }
    if (job.kind === "subscription_reconcile" && job.subscriptionId) continue;
    if (job.module === "media" || job.module === "system") {
      ["library", "library-item", "library-options", "subscriptions", "subscription", "asset-inventory", "operations", "candidates", "transfer-files"].forEach(key => keys.add(key));
    }
    if (job.module === "resources" || job.module === "sync" || job.function === "search") {
      ["operations", "resources", "resource", "resource-stats", "resource-media-options", "subscriptions", "subscription", "candidates", "season-aliases"].forEach(key => keys.add(key));
    }
  }
  return keys;
}


interface Tracked {
  id: string;
  addedAt: number;
  reviewScope?: string;
}

function scopeAllows(item: Tracked, scope: string | null | undefined): boolean {
  return item.reviewScope === undefined || (typeof item.reviewScope === "string" &&
    /^[a-f0-9]{64}$/.test(item.reviewScope) && item.reviewScope === scope);
}

function loadTracked(scope: string | null | undefined): Tracked[] {
  try {
    const value = JSON.parse(readStored(STORAGE_KEY) || "[]");
    const cutoff = Date.now() - MAX_AGE;
    return Array.isArray(value)
      ? value.filter(
          (item) =>
            typeof item?.id === "string" &&
            Number(item?.addedAt || 0) > cutoff && scopeAllows(item, scope),
        ).slice(-20)
      : [];
  } catch {
    return [];
  }
}

export function JobTrackerProvider({ children }: { children: ReactNode }) {
  const { authenticated, fileReviewScope } = useAuth();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [tracked, setTracked] = useState<Tracked[]>(()=>loadTracked(fileReviewScope));
  const allowedTracked = useMemo(() => tracked.filter(item => scopeAllows(item,fileReviewScope)), [tracked,fileReviewScope]);
  const trackedIds = useMemo(() => allowedTracked.map((item) => item.id), [allowedTracked]);
  const [items, setItems] = useState<JobSummary[]>([]);
  const [readState, setReadState] = useState<"loading" | "ready" | "error">("loading");
  const previousStates = useRef(new Map<string, string>());
  const completionTimers = useRef(new Map<string, number>());
  const action = useActionFeedback();
  const confirmation = useConfirm();

  const track = useCallback((job: AsyncJobResponse, reviewScope?: string) => {
    if (reviewScope !== undefined && reviewScope !== fileReviewScope) return;
    const id = /^(job|media|resource|telegram):/.test(job.jobId)
      ? job.jobId
      : `job:${job.jobId}`;
    setTracked((current) => {
      const scoped = current.filter(item => scopeAllows(item,fileReviewScope));
      const existing = scoped.find(item => item.id === id);
      if (existing && (!reviewScope || existing.reviewScope === reviewScope)) return current;
      return [...scoped.filter(item => item.id !== id), { id, addedAt: Date.now(), ...(reviewScope ? {reviewScope} : {}) }].slice(-20);
    });
  }, [fileReviewScope]);

  useEffect(() => {
    configureApi({
      onJob: (job, reviewScope) => {
        track(job, reviewScope);
        // Keep the task center read model in sync with async actions started
        // from any page, including pages that are not currently displaying
        // the job list.
        void Promise.all([
          queryClient.invalidateQueries({ queryKey: ["jobs"] }),
          queryClient.invalidateQueries({ queryKey: ["job-summary"] }),
          queryClient.invalidateQueries({ queryKey: ["dashboard"] }),
        ]);
      },
    });
    return () => configureApi({ onJob: null });
  }, [queryClient, track]);
  useEffect(() => () => {
    completionTimers.current.forEach((timer) => window.clearTimeout(timer));
    completionTimers.current.clear();
  }, []);
  useEffect(() => {
    writeStored(STORAGE_KEY, JSON.stringify(allowedTracked));
  }, [allowedTracked]);

  useEffect(() => {
    if (!authenticated || trackedIds.length === 0) {
      setReadState("loading");
      setItems([]);
      return;
    }
    let stopped = false;
    let inFlight = false;
    let timer: number | undefined;
    let failures = 0;
    const controller = new AbortController();
    const refresh = async () => {
      if (document.hidden || stopped || inFlight) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined;
      inFlight = true;
      let nextPoll = 3000;
      const query = trackedIds
        .map((id) => `ids=${encodeURIComponent(id)}`)
        .join("&");
      try {
        const result = await timedApi<{
          items: JobSummary[];
          missingIds: string[];
        }>(`/api/v1/jobs/track?${query}`, { signal: controller.signal });
        if (stopped) return;
        failures = 0;
        if (result.items.length && result.items.every((item) => item.state === "waiting_retry" && item.nextRunAt)) {
          const nearest = Math.min(...result.items.map((item) => Date.parse(item.nextRunAt!)));
          if (Number.isFinite(nearest)) nextPoll = Math.max(3000, Math.min(60000, nearest - Date.now()));
        }
        setItems(result.items);
        setReadState("ready");
        if (result.missingIds.length) {
          setTracked((current) =>
            current.filter((item) => !result.missingIds.includes(item.id)),
          );
        }
        for (const id of previousStates.current.keys()) {
          if (!trackedIds.includes(id)) previousStates.current.delete(id);
        }
        const completed = result.items.filter(item => ["succeeded", "failed", "cancelled"].includes(item.state)
          && previousStates.current.get(item.id) !== item.state);
        result.items.forEach(item => previousStates.current.set(item.id, item.state));
        if (completed.length) {
          // Completion is the point at which facts have changed, not enqueue.
          // Invalidate active views only; inactive pages refresh when reopened.
          const keys = completionKeys(completed);
          for (const key of keys) {
            void queryClient.invalidateQueries({ queryKey: [key] });
          }
          const subscriptionIds = new Set(completed.flatMap((job) =>
            job.kind === "subscription_reconcile" && job.subscriptionId ? [job.subscriptionId] : [],
          ));
          if (subscriptionIds.size && !keys.has("subscriptions")) {
            void queryClient.invalidateQueries({ queryKey: ["subscriptions"] });
          }
          for (const id of subscriptionIds) {
            if (!keys.has("subscription")) {
              void queryClient.invalidateQueries({ queryKey: ["subscription", id], exact: true });
            }
            void queryClient.invalidateQueries({ queryKey: ["subscription-history", id] });
          }
        }
        for (const item of result.items) {
          if (!["succeeded", "cancelled"].includes(item.state)) continue;
          if (completionTimers.current.has(item.id)) continue;
          const delay = item.state === "succeeded" ? 8000 : 5000;
          const id = window.setTimeout(() => {
            setTracked((current) =>
              current.filter((entry) => entry.id !== item.id),
            );
            completionTimers.current.delete(item.id);
          }, delay);
          completionTimers.current.set(item.id, id);
        }
      } catch {
        if (!stopped) setReadState("error");
        // Keep the last snapshot and reduce load while the service recovers.
        failures = Math.min(failures + 1, 5);
        nextPoll = Math.min(60_000, 3000 * 2 ** failures);
      } finally {
        inFlight = false;
        if (!stopped) timer = window.setTimeout(refresh, nextPoll);
      }
    };
    const visible = () => {
      if (!document.hidden) void refresh();
    };
    document.addEventListener("visibilitychange", visible);
    window.addEventListener("online", visible);
    void refresh();
    return () => {
      stopped = true;
      controller.abort();
      if (timer) clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
      window.removeEventListener("online", visible);
    };
  }, [authenticated, trackedIds, queryClient]);

  const sorted = useMemo(
    () =>
      items.filter(item => trackedIds.includes(item.id)).sort((a, b) => {
        const rank: Record<string, number> = {
          waiting_user: 0,
          failed: 1,
          running: 2,
          queued: 3,
          waiting_retry: 4,
          waiting_resource: 5,
          succeeded: 6,
          cancelled: 7,
        };
        return (rank[a.state] ?? 8) - (rank[b.state] ?? 8);
      }),
    [items, trackedIds],
  );

  const dismiss = (id: string) =>
    setTracked((current) => current.filter((item) => item.id !== id));
  const open = (item: JobSummary) => {
    const review = episodeReviewAction(item);
    if (review) return navigate(review.href);
    if (item.id.startsWith("media:") && item.subscriptionId) {
      navigate(subscriptionUrl(item));
    } else {
      navigate(`/jobs/${encodeURIComponent(item.id)}`);
    }
  };

  const groups = [
    { states: ["watch_record"], label: "转存记录" },
    { states: ["failed", "waiting_user"], label: "待处理" },
    { states: ["queued", "running", "cancel_requested"], label: "在进行" },
    { states: ["waiting_resource", "waiting_retry"], label: "在等待" },
    { states: ["succeeded"], label: "已完成" },
    { states: ["cancelled"], label: "已取消" },
  ];
  const followBreakdown = groups.flatMap(group => {
    const count = sorted.filter(item => group.states.includes(item.watchReason === "no_selectable_source" ? "waiting_resource" : transferWatchLabel(item.watchReason) ? "watch_record" : item.state)).length;
    return count ? [`${count} 项${group.label}`] : [];
  }).join("、");
  const summary = trackedIds.length ? [
    `本浏览器跟进 ${trackedIds.length} 项任务`,
    followBreakdown && `其中 ${followBreakdown}`,
    readState === "error" && "进度读取失败",
  ].filter(Boolean).join("，") : "";
  const content = <>
    {confirmation.element}
    {readState === "error" && <p role="status">{sorted.length ? "进度暂未更新，显示上次结果。" : "跟进任务读取失败，稍后自动重试。"}</p>}
    {trackedIds.length > 0 && readState === "loading" && !sorted.length ? <Loading /> :
      sorted.length ? <section className="system-status-list" aria-label="我触发的任务">
        {sorted.map(item => <article className="mini-job list-row" key={item.id}>
          <Button variant="ghost" className="mini-job-main" onClick={() => open(item)}>
            <strong>{item.title}</strong>
            <span>{item.functionLabel ? `${item.functionLabel} · ` : ""}{transferWatchLabel(item.watchReason) ?? ((item.kind !== "media_pipeline" && currentJobStage(item)) || taskStateLabel(item))}</span>
            {item.state === "running" && !transferWatchLabel(item.watchReason) && <progress aria-label="任务进度" max={100} value={item.progress?.percent ?? undefined} />}
          </Button>
          {item.canRetry && !episodeReviewAction(item) && (
            <Button variant="ghost" disabled={action.busy}
              aria-label={`${jobRetryLabel(item)}：${item.title}`}
              onClick={event => {
                // WebKit does not always focus a tapped button before the dialog opens.
                if (item.canResubmit) event.currentTarget.focus({ preventScroll: true });
                requestJobRetry(item, confirmation.ask, () =>
                  void action.run(() => post(`/api/v1/jobs/${encodeURIComponent(item.id)}/retry`), "已重试"));
              }}>
              {jobRetryLabel(item)}
            </Button>
          )}
          {["failed", "waiting_user", "waiting_resource"].includes(item.state) && (
            <Button variant="outline" size="icon" aria-label={`不再跟进：${item.title}`} onClick={() => dismiss(item.id)}>×</Button>
          )}
        </article>)}
      </section> : readState !== "error" && <Empty>暂无跟进任务</Empty>}
    <ActionNotice feedback={action.feedback} />
  </>;

  return <JobFollowContext.Provider value={authenticated ? { count: trackedIds.length, summary, content } : {
    count: 0, summary: "", content: null,
  }}>{children}</JobFollowContext.Provider>;
}

export function stateLabel(state: string) {
  return localizedStateLabel(state);
}

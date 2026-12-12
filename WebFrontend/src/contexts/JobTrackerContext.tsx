import {
  type ReactNode,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { configureApi, post, timedApi } from "../api";
import { ActionNotice, useConfirm } from "../components/UI";
import type { AsyncJobResponse, JobSummary } from "../types";
import { episodeReviewAction, jobRetryLabel, requestJobRetry, subscriptionUrl, taskStateLabel } from "../features/jobs/presentation";
import { pipelineStageLabel, stateLabel as localizedStateLabel } from "../uiLabels";
import { useAuth } from "./AuthContext";
import { useActionFeedback } from "../hooks";
import { readStored, writeStored } from "../storage";

const STORAGE_KEY = "automedia.activeJobs.v1";
const COLLAPSED_KEY = "automedia.jobTracker.collapsed";
const MAX_AGE = 24 * 60 * 60 * 1000;

function completionKeys(jobs: JobSummary[]) {
  const keys = new Set(["jobs", "job", "job-summary", "dashboard", "notifications"]);
  for (const job of jobs) {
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
}

function loadTracked(): Tracked[] {
  try {
    const value = JSON.parse(readStored(STORAGE_KEY) || "[]");
    const cutoff = Date.now() - MAX_AGE;
    return Array.isArray(value)
      ? value.filter(
          (item) =>
            typeof item?.id === "string" &&
            Number(item?.addedAt || 0) > cutoff,
        ).slice(-20)
      : [];
  } catch {
    return [];
  }
}

export function JobTrackerProvider({ children }: { children: ReactNode }) {
  const { authenticated } = useAuth();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const [tracked, setTracked] = useState<Tracked[]>(loadTracked);
  const trackedIds = useMemo(() => tracked.map((item) => item.id), [tracked]);
  const [items, setItems] = useState<JobSummary[]>([]);
  const [collapsed, setCollapsed] = useState(
    readStored(COLLAPSED_KEY) !== "false",
  );
  const previousStates = useRef(new Map<string, string>());
  const completionTimers = useRef(new Map<string, number>());
  const action = useActionFeedback();
  const confirmation = useConfirm();

  const track = (job: AsyncJobResponse) => {
    const id = /^(job|media|resource|telegram):/.test(job.jobId)
      ? job.jobId
      : `job:${job.jobId}`;
    setTracked((current) => {
      if (current.some((item) => item.id === id)) return current;
      return [...current, { id, addedAt: Date.now() }].slice(-20);
    });
  };

  useEffect(() => {
    configureApi({
      onJob: (job) => {
        track(job);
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
  }, [queryClient]);
  useEffect(() => () => {
    completionTimers.current.forEach((timer) => window.clearTimeout(timer));
    completionTimers.current.clear();
  }, []);
  useEffect(() => {
    writeStored(STORAGE_KEY, JSON.stringify(tracked));
  }, [tracked]);
  useEffect(() => {
    writeStored(COLLAPSED_KEY, String(collapsed));
  }, [collapsed]);

  useEffect(() => {
    if (!authenticated || trackedIds.length === 0) {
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
      [...items].sort((a, b) => {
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
        return rank[a.state] - rank[b.state];
      }),
    [items],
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

  const retryJob = sorted[0];
  return (
    <>
      {children}
      {authenticated && confirmation.element}
      {authenticated && sorted.length > 0 && !/^\/(jobs|config|subscriptions\/tmdb|library\/import)(\/|$)/.test(location.pathname) && (
        <aside className={`job-float ${collapsed ? "collapsed" : ""}`} aria-label="我触发的任务">
          <button
            className="job-float-head"
            aria-expanded={!collapsed}
            aria-label={collapsed ? "展开我触发的任务" : "收起我触发的任务"}
            onClick={() => setCollapsed((value) => !value)}
          >
            <span>任务进度</span>
            <span className="pill">
              {sorted.filter((item) => item.state === "running").length} 执行中
              ·{" "}
              {
                sorted.filter((item) =>
                  ["waiting_user", "failed"].includes(item.state),
                ).length
              }{" "}
              待处理
            </span>
          </button>
          {!collapsed && (
            <div className="job-float-body">
              {sorted.slice(0, 3).map((item) => (
                <article className="mini-job" key={item.id}>
                  <button className="mini-job-main" onClick={() => open(item)}>
                    <strong>{item.title}</strong>
                    <span>{item.functionLabel ? `${item.functionLabel} · ` : ""}{item.kind === "media_pipeline" || !item.stage ? taskStateLabel(item) : pipelineStageLabel(item.stage)}</span>
                    {item.state === "running" && <progress
                      max={100}
                      value={item.progress?.percent ?? undefined}
                    />}
                  </button>
                  {/* 等待资源可以一等好几天，浮窗上留一个能收起来的叉。 */}
                  {["failed", "waiting_user", "waiting_resource"].includes(item.state) && (
                    <button
                      className="icon-button"
                      aria-label="从浮窗隐藏"
                      onClick={() => dismiss(item.id)}
                    >
                      ×
                    </button>
                  )}
                </article>
              ))}
              {sorted.length > 3 && <p className="muted">+{sorted.length - 3}</p>}
              <div className="job-float-actions">
                <button onClick={() => navigate("/jobs")}>任务中心</button>
                {retryJob?.canRetry && !episodeReviewAction(retryJob) && (
                  <button
                    disabled={action.busy}
                    onClick={() => requestJobRetry(retryJob, confirmation.ask, () =>
                      void action.run(() => post(`/api/v1/jobs/${encodeURIComponent(retryJob.id)}/retry`), "已重试"))}
                  >
                    {jobRetryLabel(retryJob)}
                  </button>
                )}
              </div>
              <ActionNotice feedback={action.feedback} />
            </div>
          )}
        </aside>
      )}
    </>
  );
}

export function stateLabel(state: string) {
  return localizedStateLabel(state);
}

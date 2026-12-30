import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Trash2 } from "lucide-react";
import { useEffect } from "react";
import { exactRowAnchor, usePosterListReturn } from "../../../shared/components/posterReturn";
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api, post } from "../../../api";
import { useJobFollow } from "../JobTrackerContext";
import { ActionNotice, Empty, ErrorState, Loading, LoadMore, PageHeader, Status, useConfirm } from "../../../shared/ui";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import type { components } from "../../../generated/api";
import { readStored, writeStored } from "../../../storage";
import type { CursorPage, JobCounts, JobSummary, JobSummaryResponse } from "../../../types";
import { transferWatchLabel, dateTimeLabel, jobAttentionLabels, resourceWaitLabels, sourceLabel } from "../../../uiLabels";
import { currentJobStage, timeoutReason, jobDetailUrl, taskStateLabel } from "../presentation";
import { DecisionInbox } from "../components/DecisionInbox";
import { decisionHref, useDecisionInbox } from "../decisionInbox";
import { taskRedirectState, taskSectionRedirect } from "../taskNavigation";
import { ResourceReviewPanel } from "../../resources/components/ResourceReviewPanel";

function jobMetadata(job: JobSummary, state: string) {
  const stage = currentJobStage(job);
  const action = job.functionLabel;
  const showAction = action && !job.title.includes(action) && !stage.includes(action);
  const labels = [showAction && action, stage, job.source && sourceLabel(job.source)];
  return [...new Set(labels.filter(label => label && label !== state))].join(" · ");
}

const functions = [
  ["search", "检索"],
  ["transfer", "转存"],
  ["organize", "整理"],
  ["strm", "STRM"],
  ["delivery", "交付"],
  ["sync", "同步与索引"],
  ["system", "系统作业"],
] as const;

// 先按处理状态分组，再按功能筛选。
const buckets = [
  { key: "attention", label: "待我处理", states: "waiting_user,failed", counts: ["waitingUser", "failed"] },
  { key: "running", label: "进行中", states: "running,queued", counts: ["running", "queued"] },
  { key: "waiting", label: "等待中", states: "waiting_resource,waiting_retry", counts: ["waitingResource", "waitingRetry"] },
  { key: "watch", label: "转存记录", states: "waiting_user,failed", counts: [] },
  { key: "done", label: "处理记录", states: "succeeded,cancelled,failed", counts: ["succeeded", "cancelled", "failed"] },
] as const;

// 仅提示持续积压的队列。
const BACKLOG_SECONDS = 600;

function waitLabel(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `${hours} 小时` : `${Math.floor(hours / 24)} 天`;
}

// 运行中显示进度条；中断状态仅显示已完成数量。
function JobProgress({ job }: { job: JobSummary }) {
  if (transferWatchLabel(job.watchReason)) return null;
  const total = job.progress?.total ?? null;
  const current = job.progress?.current ?? 0;
  const unit = job.progress?.unit || "";
  const partial = total != null && total > 0 && current > 0 && current < total;
  if (job.state === "running") {
    return (
      <div className="progress-row">
        <progress max={100} value={total != null && total > 0 ? job.progress?.percent ?? undefined : undefined} />
        <span>{total != null && total > 0 ? `${current}/${total} ${unit}` : "处理中"}</span>
      </div>
    );
  }
  // 等待资源停在第 2 阶段是因为它压根没开始，不是因为它走到了那里。
  // 「已处理 2/11 阶段」在这里只是一个会被读成进度的常数。
  if (!partial || job.state === "waiting_resource") return null;
  const stopped = job.state === "cancelled" ? "取消前完成" : job.state === "failed" ? "中断于" : "已处理";
  return <p className="job-progress-note">{stopped} {current}/{total} {unit}</p>;
}

function jobReason(job: JobSummary): string {
  if (job.watchReason === "record") return "";
  if (job.watchReason === "no_selectable_source") return "当前来源均不可选，未重新下载";
  if (job.watchReason === "incomplete_history") return "历史清单不完整，无法核验原文件";
  return timeoutReason(job) || job.error?.message || job.error?.code || job.deliveryHoldReason
    || (job.resourceWait ? resourceWaitLabels[job.resourceWait.reason] : "")
    || job.providerMessage || job.assetDeliveryReason || "";
}

export function JobsPage({ section }: { section?: "inbox" | "queue" | "follow" } = {}) {
  const { pathname, search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  if (params.get("view") === "logs") {
    params.delete("view");
    return <Navigate replace to={{ pathname: "/system/logs", search: params.toString(), hash }} state={state} />;
  }
  if (section === "follow" || params.get("follow") === "1") return <JobsFollowPage />;
  const job = params.get("job") || params.get("task");
  if (job) {
    params.delete("job");
    params.delete("task");
    const listParams = new URLSearchParams();
    for (const key of ["state", "history", "function", "attention", "scope", "after", "view"]) {
      const value = params.get(key);
      if (value && (key !== "view" || value === "reviews")) listParams.set(key, value);
    }
    // Only carry read-only list filters; never forward an action to a job.
    return <Navigate replace to={{ pathname: jobDetailUrl(job), hash }} state={{
      ...state, jobListPath: pathname, jobSearch: listParams.toString(),
    }} />;
  }
  return <JobsSectionGate section={section} />;
}

function JobsFollowPage() {
  const follow = useJobFollow();
  return <>
    <PageHeader title="我触发的任务" extra={<Button asChild variant="outline"><Link to="/jobs/queue">查看全部任务</Link></Button>} />
    {follow.content}
  </>;
}

function useJobSummary(view: string | null) {
  return useQuery({
    queryKey: ["job-summary"],
    queryFn: async ({ signal }) => {
      const result = await api<JobSummaryResponse>("/api/v1/jobs/summary", { signal });
      if (!result || typeof result !== "object" || Array.isArray(result)) throw new Error("任务中心暂未返回有效数据");
      return result;
    },
    staleTime: 3000,
    refetchInterval: () => document.hidden || view === "reviews" ? false : 3000,
  });
}

function JobsSectionGate({ section }: { section?: "inbox" | "queue" }) {
  const location = useLocation();
  const summary = useJobSummary(new URLSearchParams(location.search).get("view"));
  // An absent response (including a transient failure) says nothing about
  // capabilities. Never flash legacy decision controls or fetch human jobs.
  if (!summary.data) {
    if (summary.isError || summary.isPaused) return <>
      <p role="alert">暂时无法读取任务中心</p>
      <Button variant="outline" disabled={summary.isFetching} onClick={() => void summary.refetch()}>重新读取</Button>
    </>;
    return <Loading role="status">正在加载任务中心…</Loading>;
  }
  if (summary.data.decisionInbox === true && summary.data.decisionDeepLinks === true) {
    const target = taskSectionRedirect(location.pathname, location.search);
    if (target) return <Navigate replace to={target + location.hash}
      state={taskRedirectState(location.state, location.pathname + location.search, target)} />;
  }
  return <JobsQueuePage section={section} summary={summary} />;
}

function JobsQueuePage({ section, summary }: { section?: "inbox" | "queue"; summary: ReturnType<typeof useJobSummary> }) {
  const follow = useJobFollow();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const view = params.get("view") === "reviews" ? "reviews" : "jobs";
  const requestedBucket = params.get("state");
  const storedBucket = readStored("automedia.jobs.state");
  // 功能筛选按当前分段重置。旧链接的 module 值无法对应到当前功能，落到默认视图。
  const activeFunction = params.get("function") || "";
  const reason = params.get("attention") || "";
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const canonical = summary.data?.decisionInbox === true && summary.data?.decisionDeepLinks === true;
  const isInboxSection = section === "inbox";
  const isQueueSection = section === "queue";
  const inboxScope = view === "reviews" || canonical && (isInboxSection || requestedBucket === "attention") && params.get("scope") === "resources" ? "resources" : "all";
  const canReadInbox = summary.data?.decisionInbox === true;
  const filteredInbox = !!activeFunction || Object.hasOwn(jobAttentionLabels, reason);
  const needsInbox = canReadInbox && (!canonical || (isInboxSection && !filteredInbox));
  const inbox = useDecisionInbox(inboxScope, needsInbox, params.get("after") || "");
  const inboxTotal = inbox.data?.pages[0]?.total;
  const countOf = (functionName: string, keys: readonly (keyof JobCounts)[]) => {
    const values = summary.data?.functions?.[functionName];
    return keys.reduce<number>((total, key) => {
      const value = values?.[key];
      return total + (typeof value === "number" ? value : 0);
    }, 0);
  };
  const countBucket = (name: typeof functions[number][0], key: typeof buckets[number]["key"]) => {
    const group = buckets.find(row => row.key === key)!;
    if (key === "watch") return summary.data?.watchFunctions?.[name] || 0;
    const human = summary.data?.humanFunctions?.[name];
    if (key === "attention" && human != null) return human;
    const history = summary.data?.historyFunctions?.[name];
    if (key === "done" && history != null) return history;
    return countOf(name, group.counts);
  };
  const bucketTotal = (key: typeof buckets[number]["key"]) => {
    const data = summary.data;
    // Go can provide exact global counts without a breakdown by function.
    // A missing breakdown does not mean there are no jobs in the database.
    if ((!data?.functions || !Object.keys(data.functions).length) && data?.counts && key !== "watch") {
      const keys = buckets.find(row => row.key === key)!.counts;
      return keys.reduce<number>((n, state) => n + (data.counts?.[state] ?? 0), 0);
    }
    return functions.reduce((total, [name]) => total + countBucket(name, key), 0);
  };
  const hasAttention = (canReadInbox ? inboxTotal || 0 : bucketTotal("attention")) > 0;
  const visibleBuckets = (isQueueSection ? buckets.slice(1) : buckets)
    .filter(item => item.key !== "watch" || bucketTotal("watch") > 0 || requestedBucket === "watch");
  const explicitBucket = visibleBuckets.find(item => item.key === requestedBucket);
  const fallbackBucket = visibleBuckets.find(item => item.key === storedBucket) || visibleBuckets[0];
  const implicitBucket = !isQueueSection && hasAttention ? buckets[0] : fallbackBucket;
  const bucket = isInboxSection
    ? buckets[0]
    : explicitBucket || (requestedBucket ? visibleBuckets[0] : implicitBucket);
  const chooseDefault = !isInboxSection && view === "jobs" && !requestedBucket;
  const loadingDefault = chooseDefault && (summary.isPending || (!isQueueSection && canReadInbox && inbox.isPending));
  useEffect(() => {
    if (!chooseDefault || loadingDefault) return;
    // Pin the initial view so polling can't move the user to another group.
    setParams(current => {
      const next = new URLSearchParams(current);
      next.set("state", implicitBucket.key);
      return next;
    }, { replace: true });
  }, [chooseDefault, loadingDefault, implicitBucket.key, setParams]);
  const attention = bucket.key === "attention" && Object.hasOwn(jobAttentionLabels, reason) ? reason : "";
  const showInbox = canReadInbox && bucket.key === "attention" && !activeFunction && !attention;
  // A scope-less old function link meant all executions; modern selections
  // carry an explicit scope so changing one filter never clears the other.
  const queueHistory = bucket.key === "done" && isQueueSection;
  const historyScope = params.get("history");
  const failuresOnly = queueHistory && (historyScope === "failed"
    || (historyScope !== "all" && !activeFunction));
  const poll = useVisiblePollInterval(3000);
  const list = useInfiniteQuery({
    queryKey: ["jobs", bucket.key, activeFunction, attention, failuresOnly],
    initialPageParam: "",
    queryFn: ({ pageParam, signal }) => api<CursorPage<JobSummary>>(
      `/api/v1/jobs?states=${failuresOnly ? "failed" : bucket.states}&limit=100`
      + (bucket.key === "attention" ? "&disposition=human" : bucket.key === "watch" ? "&disposition=watch" : bucket.key === "done" ? "&disposition=history" : "")
      + (activeFunction ? `&function=${encodeURIComponent(activeFunction)}` : "")
      + (attention ? `&attention=${encodeURIComponent(attention)}` : "")
      + (pageParam ? `&cursor=${encodeURIComponent(pageParam)}` : ""),
      { signal },
    ),
    getNextPageParam: last => last.nextCursor || undefined,
    enabled: view === "jobs" && !loadingDefault && !showInbox,
    // Preserve loaded rows and refresh cursors together, not every page every
    // three seconds. React keeps their stable keys while the data catches up.
    refetchInterval: query => poll && poll * Math.max(1, query.state.data?.pages.length ?? 1),
  });
  const jobs = [...new Map(list.data?.pages.flatMap(page => page.items).map(job => [job.id, job])).values()];
  // 只列这一段里真有任务的功能。空的功能给不出任何信息，却要占一个可点的位置。
  const chips = functions
    .map(([name, label]) => ({ name, label, count: failuresOnly ? countOf(name, ["failed"]) : countBucket(name, bucket.key) }))
    .filter((chip) => chip.count > 0 || chip.name === activeFunction);
  // 积压告警和下面的筛选条用同一套功能名：告警里写的「检索」，点一下就能在
  // 筛选条里找到同名的那一格。lane 是后端调度的实现细节，界面上不该出现。
  const backlog = functions
    .map(([name, label]) => ({
      label,
      ...(summary.data?.queue?.[name] || { queued: 0, running: 0, oldestWaitSeconds: 0 }),
    }))
    .filter((queue) => (queue.queued || 0) > 0
      && (queue.oldestWaitSeconds || 0) >= BACKLOG_SECONDS);
  const selectBucket = (key: string) => {
    if (key === bucket.key) return;
    writeStored("automedia.jobs.state", key);
    if (section && key === "attention") {
      navigate("/jobs/inbox");
      return;
    }
    setParams({ state: key });
  };
  const selectHistoryScope = (scope: "failed" | "all") => {
    if ((scope === "failed") === failuresOnly) return;
    setParams({ state: "done", ...(activeFunction ? { function: activeFunction } : {}), history: scope });
  };
  const selectFilters = (functionName: string, selectedAttention: string) => {
    if (functionName === activeFunction && selectedAttention === attention) return;
    setParams({
      ...(!isInboxSection ? { state: bucket.key } : {}),
      ...(functionName ? { function: functionName } : {}),
      ...(queueHistory ? { history: failuresOnly ? "failed" : "all" } : {}),
      ...(selectedAttention ? { attention: selectedAttention } : {}),
    });
  };
  const clearCompleted = () => void action.run(async () => {
    const result = await post<{
      deletedJobs: number;
      hiddenMediaTasks: number;
      clearedAt: string;
    }>("/api/v1/jobs/clear-completed");
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["jobs"] }),
      queryClient.invalidateQueries({ queryKey: ["job-summary"] }),
      queryClient.invalidateQueries({ queryKey: ["decision-inbox"] }),
      queryClient.invalidateQueries({ queryKey: ["job"] }),
      queryClient.invalidateQueries({ queryKey: ["dashboard"] }),
    ]);
    return result;
  }, (result) => {
    const total = result.deletedJobs + result.hiddenMediaTasks;
    return total
      ? `已清理 ${total} 个任务，媒体历史保留`
      : "暂无已完成任务";
  });
  const clearFailed = () => {
    void action.run(async () => {
      const result = await post<components["schemas"]["ClearFailedResponse"]>("/api/v1/jobs/clear-failed");
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"] }),
        queryClient.invalidateQueries({ queryKey: ["job"] }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"] }),
        queryClient.invalidateQueries({ queryKey: ["decision-inbox"] }),
        queryClient.invalidateQueries({ queryKey: ["dashboard"] }),
        queryClient.invalidateQueries({ queryKey: ["notifications"] }),
      ]);
      return result;
    }, (result) => {
      const media = result.hiddenMediaTasks || 0;
      return media
        ? `已清除 ${result.deletedJobs + media} 条失败记录，媒体历史与重试能力保留`
        : `已删除 ${result.deletedJobs} 条失败记录`;
    });
  };
  const currentReturn = location.pathname + (params.size ? "?" + params : "");
  const originRow = exactRowAnchor(location.state?.rowAnchor, currentReturn);
  const pages = list.data?.pages.length ?? 0;
  const hasOrigin = !!originRow && jobs.some(job => job.id === originRow.id);
  // A full detail reload drops React Query's cache. Only re-read history
  // pages already visited, with a small upper bound and no retry on failure.
  const { fetchNextPage, hasNextPage, isFetching, isError } = list;
  useEffect(() => {
    if (originRow && pages && !hasOrigin && hasNextPage && !isFetching && !isError && pages < Math.min(originRow.pages, 10)) {
      void fetchNextPage({cancelRefetch: false});
    }
  }, [originRow, pages, hasOrigin, hasNextPage, isFetching, isError, fetchNextPage]);
  const rowReturn = usePosterListReturn(currentReturn, jobs.length, ["jobs", bucket.key, activeFunction, attention, failuresOnly]);

  return (
    <>
      <PageHeader
        title={view === "reviews" ? "资源待确认" : isInboxSection ? "待我处理" : isQueueSection ? "作业队列" : "任务中心"}
        extra={view === "jobs" && follow.count > 0 && <Button asChild variant="outline"><Link to="/jobs/follow">查看跟进任务</Link></Button>}
        actions={view !== "jobs" || bucket.key !== "done" ? [] : [
          {
            key: "clear-completed",
            label: "清理已完成记录",
            icon: <Trash2 size={16} />,
            overflow: true,
            danger: true,
            disabled: action.busy || !!summary.error || !summary.data?.clearableCount,
            onSelect: () => confirmation.ask({
              title: "清理已完成记录",
              message: `清理约 ${summary.data?.clearableCount || 0} 条已完成记录？不限当前筛选。系统作业记录会删除，媒体与媒体历史保留。`,
              confirmLabel: "确认清理",
              onConfirm: clearCompleted,
            }),
          },
          {
            key: "clear-failed",
            label: "清除失败记录",
            icon: <Trash2 size={16} />,
            overflow: true,
            danger: true,
            disabled: action.busy || !summary.data?.clearableFailedCount,
            onSelect: () => confirmation.ask({
              title: "清除失败记录",
              message: `清除 ${summary.data?.clearableFailedCount || 0} 条失败记录？待核对的转存、媒体历史和重试能力会保留。系统作业记录删除后不可重试。`,
              confirmLabel: "确认清除",
              onConfirm: clearFailed,
            }),
          },
        ]}
      />
      {view === "reviews" ? (summary.isPending ? <Loading /> : canReadInbox ? <DecisionInbox inbox={inbox} scope={inboxScope} search={params.toString()} /> : <ResourceReviewPanel search={params.toString()} />) : (
        <>
          {!isInboxSection && <div className="module-tabs" role="group" aria-label="按状态查看">
            {visibleBuckets.map((item) => (
              <Button variant="outline"
                key={item.key}
                aria-pressed={bucket.key === item.key}
                className={bucket.key === item.key ? "active" : ""}
                onClick={() => selectBucket(item.key)}
              >
                <span>{item.label}</span>
                {summary.data && (item.key === "attention" && canReadInbox ? inboxTotal != null && <b>{inboxTotal}</b> : <b>{bucketTotal(item.key)}</b>)}
              </Button>
            ))}
          </div>}
          {queueHistory && <div className="module-tabs" role="group" aria-label="作业记录范围">
            <Button variant="outline" aria-pressed={failuresOnly} className={failuresOnly ? "active" : ""} onClick={() => selectHistoryScope("failed")}>失败记录</Button>
            <Button variant="outline" aria-pressed={!failuresOnly} className={!failuresOnly ? "active" : ""} onClick={() => selectHistoryScope("all")}>全部执行</Button>
          </div>}
          {bucket.key === "watch" && <p className="muted">查看记录不会重新下载。</p>}
          {isInboxSection && bucketTotal("watch") > 0 && <Button asChild variant="ghost"><Link to="/jobs/queue?state=watch">
            查看转存记录 · {bucketTotal("watch")}
          </Link></Button>}
          {(!canonical || bucket.key !== "attention") && (chips.length > 1 || activeFunction) && (
            <div className="job-chips" aria-label="按功能筛选">
              <Button variant="outline"
                aria-pressed={!activeFunction}
                className={activeFunction ? "" : "active"}
                onClick={() => selectFilters("", attention)}
              >
                全部
              </Button>
              {chips.map((chip) => (
                <Button variant="outline"
                  key={chip.name}
                  aria-pressed={activeFunction === chip.name}
                  className={activeFunction === chip.name ? "active" : ""}
                  onClick={() => selectFilters(chip.name, attention)}
                >
                  {chip.label}{!failuresOnly && ` ${chip.count}`}
                </Button>
              ))}
            </div>
          )}
          {!canonical && bucket.key === "attention" && (
            <div className="job-chips">
              <NativeSelect aria-label="按处理原因筛选" value={attention}
                onChange={event => selectFilters(activeFunction, event.target.value)}>
                <option value="">全部处理原因</option>
                {Object.entries(jobAttentionLabels).map(([value, label]) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </NativeSelect>
            </div>
          )}
          {canonical && bucket.key === "attention" && (attention || activeFunction) && <div className="inbox-toolbar"><Button variant="ghost" onClick={() => selectFilters("", "")}>清除筛选 · 查看所有待办</Button></div>}
          {canonical && bucket.key === "attention" && !attention && !activeFunction && (
            <div className="inbox-toolbar">
              <Label className="inbox-scope-field">
                <span>待办范围</span>
                <NativeSelect value={inboxScope} onChange={event => setParams({
                  ...(!isInboxSection ? { state: "attention" } : {}),
                  ...(event.target.value === "resources" ? { scope: "resources" } : {}),
                })}>
                  <option value="all">所有待办</option>
                  <option value="resources">资源相关</option>
                </NativeSelect>
              </Label>
            </div>
          )}
          {(!canonical || isQueueSection) && backlog.map((queue) => (
            <p className="queue-alert" role="status" key={queue.label}>
              <AlertTriangle size={15} />
              {queue.label}：{queue.queued} 个作业已等待 {waitLabel(queue.oldestWaitSeconds)}
            </p>
          ))}
          {confirmation.element}
          <ActionNotice feedback={action.feedback} />
          {showInbox ? <DecisionInbox inbox={inbox} scope={inboxScope} canonical={canonical} search={params.toString()} /> : loadingDefault || list.isLoading ? <Loading /> : !list.data && list.error ? <ErrorState error={list.error} /> : !jobs.length ? (
            <Empty action={activeFunction || attention
              ? <Button variant="outline" type="button" onClick={() => selectFilters("", "")}>清除筛选</Button>
              : !canonical && bucket.key !== "attention" && hasAttention
                ? <Button variant="outline" type="button" onClick={() => selectBucket("attention")}>查看待办</Button>
                : undefined}>
              {activeFunction || attention ? "没有匹配的任务" : "暂无任务"}
            </Empty>
          ) : (
            <section className="job-list" ref={rowReturn.grid}>
              {jobs.map((job) => {
                const state = transferWatchLabel(job.watchReason) ?? taskStateLabel(job);
                const metadata = jobMetadata(job, state);
                return (
                  <article className="job-card" key={job.id}>
                    <div className="job-card-body">
                      <Button variant="ghost" type="button" className="job-card-main job-title" data-poster-id={job.id} onClick={() => {
                        rowReturn.remember(job.id);
                        const origin = { posterReturnKey: rowReturn.returnKey,
                          rowAnchor: { id: job.id, url: currentReturn, top: window.scrollY, pages } };
                        const showDecision = canonical && bucket.key === "attention";
                        navigate(showDecision ? decisionHref(job.id) : jobDetailUrl(job.id), { state: {
                          jobSearch: params.toString(), jobListPath: location.pathname, ...origin,
                          decisionReturn: currentReturn,
                          ...(showDecision ? { backgroundLocation: location, decisionReturnState: origin } : {}),
                        } });
                      }}>
                        <strong>{job.title}</strong><Status value={job.state} label={state} />
                      </Button>
                      {metadata && <p className="job-metadata">{metadata}</p>}
                      {jobReason(job) && <p className={job.resourceWait ? "job-next-step" : "job-failure"}>{jobReason(job)}</p>}
                      {job.resourceWait?.nextSearchAt && <p className="job-next-step">下次补搜计划 {dateTimeLabel(job.resourceWait.nextSearchAt)}</p>}
                      {job.state === "waiting_retry" && job.nextRunAt && <p className="job-next-step">重试时间：{dateTimeLabel(job.nextRunAt)}</p>}
                      <JobProgress job={job} />
                    </div>
                  </article>
                );
              })}
            </section>
          )}
          {!showInbox && (list.hasNextPage || list.isFetchNextPageError) && <LoadMore loaded={jobs.length}
            loading={list.isFetchingNextPage} failed={list.isFetchNextPageError}
            onMore={list.hasNextPage ? () => void list.fetchNextPage() : undefined} />}
        </>
      )}
    </>
  );
}

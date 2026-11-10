import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Pause, RefreshCw, Trash2 } from "lucide-react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { components } from "../generated/api";
import { readStored, writeStored } from "../storage";
import type { CursorPage, JobCounts, JobSummary, JobSummaryResponse } from "../types";
import { pipelineStageLabel, sourceLabel } from "../uiLabels";
import { jobDetailUrl, subscriptionUrl, taskSemanticsSummary, taskStateLabel } from "./jobParts";
import { LogsPanel } from "./logsParts";

const functions = [
  ["search", "检索"],
  ["transfer", "转存"],
  ["organize", "整理"],
  ["strm", "STRM"],
  ["delivery", "资产交付"],
  ["sync", "同步与索引"],
  ["system", "系统作业"],
] as const;

// 一级分类问的是「这件事现在归谁管」：等着你处理的、机器正在跑的、在等外部
// 条件的、已经结束的。按功能分才是原来那七个标签页，可转存、整理、STRM 都是
// 一闪而过的中间态，七个标签里有五个常年是空的。功能降成二级筛选。
const buckets = [
  { key: "attention", label: "需要处理", states: "waiting_user,failed", counts: ["waitingUser", "failed"] },
  { key: "running", label: "进行中", states: "running,queued", counts: ["running", "queued"] },
  { key: "waiting", label: "等待中", states: "waiting_resource,waiting_retry", counts: ["waitingResource", "waitingRetry"] },
  { key: "done", label: "已完成", states: "succeeded,cancelled", counts: ["succeeded", "cancelled"] },
] as const;

// 一次失败会同时写进作业事件和运行日志，而运行日志过去是个平级的顶级入口，
// 界面上没有一句话交代该看哪个。两者合成任务中心的两个页签：左边是「发生了
// 什么」，右边是「当时机器在说什么」，从作业详情还能带着时间窗跳过来。
const views = [
  { key: "jobs", label: "作业队列" },
  { key: "logs", label: "运行日志" },
] as const;

// 队列里排着队不是新闻，排了很久还轮不到才是。三张常驻的队列卡片写着「0 运行 ·
// 0 排队」时占了一整行，真出事的那一行反而混在里面看不出来。
const BACKLOG_SECONDS = 600;

function waitLabel(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `${hours} 小时` : `${Math.floor(hours / 24)} 天`;
}

// 进度条的含义是「这件事正在往前走」。终态作业的条停在执行中断的位置，
// 排队中的作业根本还没开始——两者画出来都像在跑。只给真正在跑的作业留条，
// 半途失败的作业改说一句话：停在哪里是信息，进度条不是。
function JobProgress({ job }: { job: JobSummary }) {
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
  return job.error?.message || job.error?.code || job.deliveryHoldReason
    || job.providerMessage || job.assetDeliveryReason || job.presentationReason || "";
}

function jobNextStep(job: JobSummary): string {
  if (job.canSelectCandidate) return "选择资源";
  if (job.canRetry) return job.deliveryHeld ? "恢复交付" : job.canResubmit ? "重新提交转存" : "重试";
  if (job.canCancel) return "等待完成，也可以取消";
  if (job.state === "waiting_resource") return "等待匹配到资源";
  if (job.state === "waiting_retry") return "系统将自动重试";
  if (job.state === "queued") return "等待执行";
  if (job.state === "running") return "等待当前步骤完成";
  return "无需处理";
}

export function JobsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const view = params.get("view") === "logs" ? "logs" : "jobs";
  const bucket = buckets.find(
    (item) => item.key === (
      params.get("state") || readStored("mediaauto.jobs.state")
    ),
  ) || buckets[0];
  // 功能是分段内部的细分，不记忆：换一段之后，上次选的功能在这一段里多半是空的。
  // 旧的 ?module= 不再翻译：它那套 4 个模块和这里的 7 个功能对不上（media 一个
  // 就横跨转存、整理、STRM），硬折出来的筛选比不筛更容易骗人。旧链接直接落到
  // 默认视图。
  const activeFunction = params.get("function") || "";
  // Job detail used to open in a drawer over this page. Keep the old query
  // parameters working for bookmarks and the task tracker's older links.
  const legacyJobId = params.get("job") || params.get("task");
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const summary = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary"),
    // 日志页签上没有一样东西用得着这两份数据，别让它们在后台每 3 秒打一次。
    enabled: view === "jobs",
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const list = useQuery({
    queryKey: ["jobs", bucket.key, activeFunction],
    queryFn: () => api<CursorPage<JobSummary>>(
      `/api/v1/jobs?states=${bucket.states}&limit=100`
      + (activeFunction ? `&function=${encodeURIComponent(activeFunction)}` : ""),
    ),
    enabled: view === "jobs",
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const countOf = (functionName: string, keys: readonly (keyof JobCounts)[]) => {
    const values = summary.data?.functions?.[functionName];
    return keys.reduce<number>((total, key) => {
      const value = values?.[key];
      return total + (typeof value === "number" ? value : 0);
    }, 0);
  };
  const bucketTotal = (keys: readonly (keyof JobCounts)[]) =>
    functions.reduce((total, [name]) => total + countOf(name, keys), 0);
  // 只列这一段里真有任务的功能。空的功能给不出任何信息，却要占一个可点的位置。
  const chips = functions
    .map(([name, label]) => ({ name, label, count: countOf(name, bucket.counts) }))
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
    writeStored("mediaauto.jobs.state", key);
    setParams({ state: key });
  };
  const selectFunction = (functionName: string) => {
    setParams(functionName
      ? { state: bucket.key, function: functionName }
      : { state: bucket.key });
  };
  const clearCompleted = () => void action.run(async () => {
      const result = await post<{
      deletedJobs: number;
      hiddenMediaTasks: number;
      clearedAt: string;
    }>("/api/v1/jobs/clear-completed");
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["dashboard"], refetchType: "all" }),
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
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["dashboard"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["notifications"], refetchType: "all" }),
      ]);
      return result;
    }, (result) => {
      const media = result.hiddenMediaTasks || 0;
      return media
        ? `已清除 ${result.deletedJobs + media} 条失败记录，媒体历史与重试能力保留`
        : `已删除 ${result.deletedJobs} 条失败记录`;
    });
  };
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      ]);
      return result;
    }, path.endsWith("/cancel") ? "已请求取消" : "已重新排队");
  };

  if (legacyJobId) return <Navigate replace to={jobDetailUrl(legacyJobId)} />;

  return (
    <>
      <PageHeader
        title="任务中心"
        actions={view === "logs" ? [] : [
          {
            key: "clear-completed",
            label: "清空已完成",
            icon: <Trash2 size={16} />,
            overflow: true,
            danger: true,
            hint: "删除已结束的作业列表记录，媒体历史保留。",
            disabled: action.busy,
            onSelect: clearCompleted,
          },
          {
            key: "clear-failed",
            label: "清除失败记录",
            icon: <Trash2 size={16} />,
            overflow: true,
            danger: true,
            hint: "清除任务中心的失败记录，媒体历史与重试能力保留。",
            disabled: action.busy || !summary.data?.clearableFailedCount,
            onSelect: () => confirmation.ask({
              title: "清除失败记录",
              message: `清除 ${summary.data?.clearableFailedCount || 0} 条失败记录？媒体任务仅从任务中心隐藏，订阅历史与重试能力保留；系统作业记录删除后不可重试。后续出现新变化的媒体任务会重新显示。`,
              confirmLabel: "确认清除",
              onConfirm: clearFailed,
            }),
          },
        ]}
      />
      {/* 页签和下面的状态分段是两层，长得也要不一样——配置中心两层用同一种
          分段控件，结果谁也读不出层级。 */}
      <div className="view-tabs" role="tablist" aria-label="任务中心视图">
        {views.map((item) => (
          <button
            key={item.key}
            role="tab"
            aria-selected={view === item.key}
            className={view === item.key ? "active" : ""}
            onClick={() => setParams(item.key === "logs" ? { view: "logs" } : { state: bucket.key })}
          >
            {item.label}
          </button>
        ))}
      </div>
      {view === "logs" ? <LogsPanel /> : (
        <>
        <div className="module-tabs" aria-label="按状态查看">
          {buckets.map((item) => (
            <button
              key={item.key}
              aria-pressed={bucket.key === item.key}
              className={bucket.key === item.key ? "active" : ""}
              onClick={() => selectBucket(item.key)}
            >
              <span>{item.label}</span>
              <b>{bucketTotal(item.counts)}</b>
            </button>
          ))}
        </div>
        {chips.length > 1 && (
          <div className="job-chips" aria-label="按功能筛选">
            <button
              aria-pressed={!activeFunction}
              className={activeFunction ? "" : "active"}
              onClick={() => selectFunction("")}
            >
              全部
            </button>
            {chips.map((chip) => (
              <button
                key={chip.name}
                aria-pressed={activeFunction === chip.name}
                className={activeFunction === chip.name ? "active" : ""}
                onClick={() => selectFunction(chip.name)}
              >
                {chip.label} {chip.count}
              </button>
            ))}
          </div>
        )}
        {backlog.map((queue) => (
          <p className="queue-alert" role="status" key={queue.label}>
            <AlertTriangle size={15} />
            {queue.label}：{queue.queued} 个作业已等待 {waitLabel(queue.oldestWaitSeconds)}
          </p>
        ))}
        {confirmation.element}
        <ActionNotice feedback={action.feedback} />
        {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty hint="切换分类查看其他任务；定时任务在「计划与维护」设置。">暂无任务</Empty> : (
          <section className="job-list">
            {list.data.items.map((job) => (
              <article className="job-card" key={job.id}>
                <div className="job-card-body">
                  <button type="button" className="job-card-main job-title" onClick={() => navigate(jobDetailUrl(job.id))}>
                    <Status value={job.state} label={taskStateLabel(job)} /><strong>{job.title}</strong>
                  </button>
                  {taskSemanticsSummary(job) && <p className="muted">{taskSemanticsSummary(job)}</p>}
                  {jobReason(job) && <p className="job-failure">{jobReason(job)}</p>}
                  <p className="job-next-step"><span>下一步</span>{jobNextStep(job)}</p>
                  <JobProgress job={job} />
                </div>
                <div className="job-actions">
                  {job.canRetry && <button className="primary" disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`)}><RefreshCw size={15} />{job.deliveryHeld ? "恢复交付" : "重试"}</button>}
                  {job.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`)}><Pause size={15} />取消</button>}
                  {job.module === "media" && job.subscriptionId && <button onClick={() => navigate(subscriptionUrl(job))}>查看订阅</button>}
                </div>
                <details className="job-card-details">
                  <summary>任务信息</summary>
                  <p>{[job.functionLabel || "任务", pipelineStageLabel(job.stage), sourceLabel(job.source)].filter(Boolean).join(" · ")}</p>
                </details>
              </article>
            ))}
          </section>
        )}
        </>
      )}
    </>
  );
}

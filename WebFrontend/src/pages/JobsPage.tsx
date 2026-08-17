import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, RefreshCw, Trash2 } from "lucide-react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api, post, safeExternalUrl } from "../api";
import { Drawer } from "../components/Drawer";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import type { CursorPage, JobSummary } from "../types";
import { dateTimeLabel, linkStateLabel, pipelineStageLabel, providerStateLabel, sourceLabel, transferStateLabel } from "../uiLabels";

const functions = [
  ["search", "检索"],
  ["transfer", "转存"],
  ["organize", "整理"],
  ["strm", "STRM"],
  ["emby", "Emby 入库"],
  ["sync", "同步与索引"],
  ["system", "系统作业"],
] as const;

export function JobsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const legacyModule = params.get("module");
  const legacyFunction = legacyModule === "resources" || legacyModule === "media"
    ? "search"
    : legacyModule === "sync" || legacyModule === "system"
      ? legacyModule
      : null;
  const active = params.get("function")
    || legacyFunction
    || localStorage.getItem("mediavault.jobs.function")
    || "search";
  const jobId = params.get("job") || params.get("task");
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const summary = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<any>("/api/v1/jobs/summary"),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const list = useQuery({
    queryKey: ["jobs", active],
    queryFn: () =>
      api<CursorPage<JobSummary>>(`/api/v1/jobs?function=${encodeURIComponent(active)}&limit=100`),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: () => api<any>(`/api/v1/jobs/${jobId}`),
    enabled: Boolean(jobId),
    refetchInterval: jobId ? 3000 : false,
  });
  const selectFunction = (functionName: string) => {
    localStorage.setItem("mediavault.jobs.function", functionName);
    setParams({ function: functionName });
  };
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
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
    if (jobId) {
      updateParams((next) => {
        next.delete("job");
        next.delete("task");
        next.delete("action");
      });
    }
    return result;
  }, (result) => {
    const total = result.deletedJobs + result.hiddenMediaTasks;
    return total
      ? `已清理 ${total} 个已完成任务，媒体历史已保留`
      : "暂无已完成任务";
  });
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      ]);
      return result;
    }, path.endsWith("/cancel") ? "已请求安全取消" : "已从当前失败阶段重新进入队列");
  };
  return (
    <>
      <PageHeader
        title="任务中心"
        actions={
          <button disabled={action.busy} onClick={clearCompleted}>
            <Trash2 size={16} />清空已完成
          </button>
        }
      />
      <div className="module-tabs">
        {functions.map(([functionName, label]) => {
          const counts = summary.data?.functions?.[functionName] || {};
          return (
            <button
              key={functionName}
              className={active === functionName ? "active" : ""}
              onClick={() => selectFunction(functionName)}
            >
              <span>{label}</span>
              <small>
                {counts.running || 0} 运行 · {counts.waitingUser || 0} 人工 ·{" "}
                {counts.failed || 0} 失败
              </small>
            </button>
          );
        })}
      </div>
      <div className="queue-summary" aria-label="队列状态">
        {([['system', '系统与人工'], ['resources', '资源检索'], ['sync', '同步与索引']] as const).map(([lane, label]) => {
          const queue = summary.data?.queue?.[lane] || {};
          return (
            <div className="queue-summary-item" key={lane}>
              <span>{label}</span>
              <strong>{queue.running || 0} 运行 · {queue.queued || 0} 排队</strong>
              {queue.oldestWaitSeconds > 0 && <small>最长等待 {Math.floor(queue.oldestWaitSeconds / 60)} 分钟</small>}
            </div>
          );
        })}
      </div>
      <ActionNotice feedback={action.feedback} />
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>当前分类没有任务</Empty> : (
        <section className="job-list">
          {list.data.items.map((job) => (
            <article className="job-card" key={job.id}>
              <button className="job-card-main" onClick={() => {
                updateParams((next) => {
                  next.set("job", job.id);
                  next.delete("task");
                  next.delete("action");
                });
              }}>
                <div className="job-title"><Status value={job.state} label={stateLabel(job.state)} /><strong>{job.title}</strong></div>
                <p>{job.functionLabel || "任务"} · {pipelineStageLabel(job.stage)} · {sourceLabel(job.source)}</p>
                <div className="progress-row">
                  <progress max={100} value={job.progress?.percent ?? undefined} />
                  <span>{job.progress?.total != null ? `${job.progress.current}/${job.progress.total} ${job.progress.unit || ""}` : job.progress?.type === "indeterminate" ? "处理中" : ""}</span>
                </div>
              </button>
              <div className="job-actions">
                {job.canRetry && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${job.id}/retry`)}><RefreshCw size={15} />重试</button>}
                {job.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${job.id}/cancel`)}><Pause size={15} />取消</button>}
                {job.module === "media" && job.subscriptionId && <button onClick={() => navigate(subscriptionUrl(job))}>查看订阅</button>}
              </div>
            </article>
          ))}
        </section>
      )}
      {jobId && (
        <Drawer title={detail.data?.title || "任务详情"} onClose={() => updateParams((next) => { next.delete("job"); next.delete("task"); next.delete("action"); })}>
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : (
            <div className="detail-stack">
              <div className="detail-hero">
                <Status value={detail.data.state} label={stateLabel(detail.data.state)} />
                <strong>{pipelineStageLabel(detail.data.stage)}</strong>
                <p>{detail.data.functionLabel || "系统作业"}</p>
                <p>{detail.data.error?.message}</p>
              </div>
              {detail.data.transferState && <section className="transfer-status panel">
                <div className="panel-head"><h3>{detail.data.transferLabel || (detail.data.transferType === "ed2k" || detail.data.transferType === "magnet" ? "115 离线下载" : "转存")}状态</h3><Status value={detail.data.transferState} label={transferStateLabel(detail.data.transferState)} /></div>
                <div className="detail-grid">
                  <span>115 状态</span><strong>{providerStateLabel(detail.data.providerState)}</strong>
                  {detail.data.providerCode && <><span>115 返回码</span><strong>{detail.data.providerCode}</strong></>}
                  {detail.data.providerReceiveId && <><span>接收任务</span><strong>{detail.data.providerReceiveId}</strong></>}
                  {detail.data.providerProgress != null && <><span>处理进度</span><strong>{detail.data.providerProgress}%</strong></>}
                  {detail.data.providerMessage && <><span>最近结果</span><strong>{detail.data.providerMessage}</strong></>}
                  {(detail.data.transferUrl || detail.data.shareUrl) && <><span>{detail.data.transferType === "ed2k" ? "电驴地址" : detail.data.transferType === "magnet" ? "磁力地址" : "转存地址"}</span><strong className="break-all">{detail.data.transferUrl || detail.data.shareUrl}</strong></>}
                  {detail.data.transferType === "share" && detail.data.accessCode && <><span>访问码</span><strong>{detail.data.accessCode}</strong></>}
                  <span>临时目录</span><strong>{detail.data.targetDir || "未选择"}</strong>
                  <span>已等待</span><strong>{formatDuration(detail.data.elapsedSeconds)}</strong>
                  <span>下次检查</span><strong>{formatTime(detail.data.nextCheckAt)}</strong>
                  <span>共享季包</span><strong>{detail.data.sharedTransfer ? `${detail.data.relatedEpisodeCount || 0} 集共用一次转存` : "单集转存"}</strong>
                </div>
              </section>}
              {detail.data.kind === "media_pipeline" && <PipelineSteps current={detail.data.pipelineState} />}
              <h3>执行时间线</h3>
              <ol className="timeline">
                {(detail.data.events || []).map((event: any) => (
                  <li key={event.id}>
                    <strong>{event.stage ? pipelineStageLabel(event.stage) : stateLabel(event.toState || "")}</strong>
                    <p>{event.detail}</p>
                    {event.accessCode && <p>访问码 {event.accessCode}</p>}
                    {safeExternalUrl(event.shareUrl) && <p className="break-all"><a href={safeExternalUrl(event.shareUrl)!} target="_blank" rel="noreferrer">{event.shareUrl}</a></p>}
                    <time>{formatTime(event.createdAt)}</time>
                  </li>
                ))}
              </ol>
              {!!detail.data.children?.length && <><h3>阻塞子项</h3><div className="list">{detail.data.children.map((child: any) => <div className="list-row" key={child.id}><strong>{child.title}</strong><span>{childTypeLabel(child.type)}</span></div>)}</div></>}
              <div className="button-row">
                {detail.data.canRetry && <button className="primary" disabled={action.busy} onClick={() => { if (detail.data.canResubmit && !confirm("将先检查原转存；确认没有任务和文件后，只重新提交一次共享转存。继续？")) return; void act(`/api/v1/jobs/${detail.data.id}/retry`); }}><RefreshCw size={16} />{detail.data.canResubmit ? "重新提交转存" : "从失败阶段重试"}</button>}
                {detail.data.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${detail.data.id}/cancel`)}><Pause size={16} />安全取消</button>}
                {detail.data.module === "media" && detail.data.subscriptionId && <button className="primary" onClick={() => navigate(subscriptionUrl(detail.data))}>查看订阅</button>}
              </div>
              {params.get("action") === "candidates" && detail.data.domainTaskId && <Candidates taskId={detail.data.domainTaskId} onDone={() => void detail.refetch()} />}
            </div>
          )}
        </Drawer>
      )}
    </>
  );
}

function childTypeLabel(type?: string) {
  return ({
    pipeline_task: "媒体任务",
    resource_fetch: "资源检索",
    telegram_sync: "Telegram 同步",
  } as Record<string, string>)[type || ""] || type || "关联任务";
}
const pipeline = ["pending_search", "searching", "waiting_resource", "awaiting_selection", "pending_transfer", "transferring", "pending_organize", "organizing", "pending_strm", "generating_strm", "pending_emby", "awaiting_emby", "completed"];
function subscriptionUrl(job: { subscriptionId?: string; season?: number; episode?: number }) {
  const params = new URLSearchParams();
  if (job.subscriptionId) params.set("id", job.subscriptionId);
  if (job.season != null && job.episode != null) params.set("episode", `${job.season}x${job.episode}`);
  return `/subscriptions?${params.toString()}`;
}
function PipelineSteps({ current }: { current?: string }) {
  const index = pipeline.indexOf(current || "");
  return <ol className="stepper">{pipeline.map((step, position) => <li className={position <= index ? "done" : ""} key={step}>{pipelineStageLabel(step)}</li>)}</ol>;
}

function Candidates({ taskId, onDone }: { taskId: string; onDone: () => void }) {
  const action = useActionFeedback();
  const candidates = useQuery({
    queryKey: ["candidates", taskId],
    queryFn: () => api<any[]>(`/api/v1/tasks/${taskId}/candidates`),
  });
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const refreshFromCatalog = () => void action.run(async () => {
    const result = await post(`/api/v1/tasks/${taskId}/candidates/refresh`);
    await candidates.refetch();
    onDone();
    return result;
  }, "候选已刷新");
  const checkAllLinks = () => void action.run(async () => {
    const result = await post(`/api/v1/tasks/${taskId}/candidates/check`);
    await candidates.refetch();
    return result;
  }, "检测已提交");

  return (
    <section className="candidate-section">
      <div className="panel-head">
        <h3>候选资源</h3>
        <div className="button-row">
          <button disabled={action.busy} onClick={refreshFromCatalog}>
            <RefreshCw size={15} />从网络资源库刷新
          </button>
          <button disabled={action.busy} onClick={checkAllLinks}>检测全部链接</button>
        </div>
      </div>
      <ActionNotice feedback={action.feedback} />
      {!candidates.data?.length ? <Empty>网络资源库中暂无覆盖当前季集的候选</Empty> : candidates.data.map((item: any) => (
        <article className="candidate" key={item.id}>
          <div>
            <strong>{item.title}</strong>
            <p>
              {sourceLabel(item.source)} · {item.publishedAt ? dateTimeLabel(item.publishedAt) : "发布时间未知"}
              {item.coverageKind === "season_pack"
                ? ["ed2k", "magnet"].includes(item.transferType || (item.url || item.transferUrl || "").split(":", 1)[0].toLowerCase())
                  ? " · 整季资源，离线下载完成后自动处理各集"
                  : " · 整季资源，转存完成后自动处理各集"
                : item.coveredEpisodeCount > 1 ? ` · 覆盖 ${item.coveredEpisodeCount} 集` : ""}
            </p>
            {item.transferType === "share" && safeExternalUrl(item.transferUrl || item.shareURL) && <p className="break-all"><a href={safeExternalUrl(item.transferUrl || item.shareURL)!} target="_blank" rel="noreferrer">{item.transferUrl || item.shareURL}</a></p>}
            {item.transferType !== "share" && <p className="break-all">{item.transferUrl || item.shareURL}</p>}
            {item.transferType === "share" && item.accessCode && <p>访问码 {item.accessCode}</p>}
            <Status value={item.linkState || (item.transferType === "share" ? "unchecked" : "not_applicable")} label={linkStateLabel(item.linkState || "not_applicable")} />
          </div>
          <button
            className="primary"
            disabled={action.busy || (item.transferType === "share" && item.linkState === "bad")}
            onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/tasks/${taskId}/select-candidate`, {
                candidateId: item.id,
                force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState),
              });
              onDone();
              return result;
            }, "已选择资源，任务将按当前阶段继续")}
          >
            选择资源
          </button>
        </article>
      ))}
    </section>
  );
}

function formatTime(value?: string) {
  return value ? new Date(value).toLocaleString("zh-CN") : "—";
}

function formatDuration(seconds?: number | null) {
  if (seconds == null) return "—";
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

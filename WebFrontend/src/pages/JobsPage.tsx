import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, Play, RefreshCw } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import type { CursorPage, JobSummary } from "../types";

const modules = [
  ["media", "媒体入库"],
  ["resources", "资源检索"],
  ["sync", "同步与索引"],
  ["system", "系统任务"],
] as const;

export function JobsPage() {
  const [params, setParams] = useSearchParams();
  const active = params.get("module") || localStorage.getItem("mediavault.jobs.module") || "media";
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
      api<CursorPage<JobSummary>>(`/api/v1/jobs?module=${active}&limit=100`),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: () => api<any>(`/api/v1/jobs/${jobId}`),
    enabled: Boolean(jobId),
    refetchInterval: jobId ? 3000 : false,
  });
  const selectModule = (module: string) => {
    localStorage.setItem("mediavault.jobs.module", module);
    setParams({ module });
  };
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"] }),
        queryClient.invalidateQueries({ queryKey: ["job"] }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"] }),
      ]);
      return result;
    }, path.endsWith("/cancel") ? "已请求安全取消" : "已从当前失败阶段重新进入队列");
  };
  return (
    <>
      <PageHeader
        eyebrow="OPERATIONS"
        title="任务中心"
        description="查看关键异步作业的执行过程、人工节点与失败阶段。"
      />
      <div className="module-tabs">
        {modules.map(([module, label]) => {
          const counts = summary.data?.modules?.[module] || {};
          return (
            <button
              key={module}
              className={active === module ? "active" : ""}
              onClick={() => selectModule(module)}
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
                <p>{pipelineStageLabel(job.stage) || "等待执行"} · {job.source}</p>
                <div className="progress-row">
                  <progress max={100} value={job.progress?.percent ?? undefined} />
                  <span>{job.progress?.total != null ? `${job.progress.current}/${job.progress.total} ${job.progress.unit || ""}` : job.progress?.type === "indeterminate" ? "处理中" : ""}</span>
                </div>
              </button>
              <div className="job-actions">
                {job.canRetry && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${job.id}/retry`)}><RefreshCw size={15} />重试</button>}
                {job.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${job.id}/cancel`)}><Pause size={15} />取消</button>}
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
                <strong>{pipelineStageLabel(detail.data.stage) || "—"}</strong>
                <p>{detail.data.error?.message}</p>
              </div>
              {detail.data.kind === "media_pipeline" && <PipelineSteps current={detail.data.pipelineState} />}
              <h3>执行时间线</h3>
              <ol className="timeline">
                {(detail.data.events || []).map((event: any) => (
                  <li key={event.id}><strong>{event.stage || event.toState || "事件"}</strong><p>{event.detail}</p><time>{formatTime(event.createdAt)}</time></li>
                ))}
              </ol>
              {!!detail.data.children?.length && <><h3>阻塞子项</h3><div className="list">{detail.data.children.map((child: any) => <div className="list-row" key={child.id}><strong>{child.title}</strong><span>{child.type}</span></div>)}</div></>}
              <div className="button-row">
                {detail.data.canRetry && <button className="primary" disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${detail.data.id}/retry`)}><RefreshCw size={16} />从失败阶段重试</button>}
                {detail.data.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${detail.data.id}/cancel`)}><Pause size={16} />安全取消</button>}
                {detail.data.state === "waiting_user" && detail.data.domainTaskId && <button className="primary" onClick={() => setParams({ module: "media", task: `media:${detail.data.domainTaskId}`, action: "candidates" })}><Play size={16} />人工选源</button>}
              </div>
              {params.get("action") === "candidates" && detail.data.domainTaskId && <Candidates taskId={detail.data.domainTaskId} onDone={() => void detail.refetch()} />}
            </div>
          )}
        </Drawer>
      )}
    </>
  );
}

const pipeline = ["pending_search","searching","waiting_resource","awaiting_selection","pending_transfer","transferring","pending_organize","organizing","pending_strm","generating_strm","pending_emby","awaiting_emby","completed"];
const pipelineLabels: Record<string, string> = { pending_search: "待搜索", searching: "搜索中", waiting_resource: "等待资源入库", awaiting_selection: "待人工选源", pending_transfer: "待转存", transferring: "转存中", pending_organize: "待整理", organizing: "整理中", pending_strm: "待生成 STRM", generating_strm: "生成中", pending_emby: "待 Emby 入库", awaiting_emby: "入库确认中", completed: "已入库" };
function pipelineStageLabel(stage?: string) { return stage ? pipelineLabels[stage] || stage : ""; }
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
  }, "已从本地资源库刷新候选，未请求第三方服务");
  const checkAllLinks = () => void action.run(async () => {
    const result = await post(`/api/v1/tasks/${taskId}/candidates/check`);
    await candidates.refetch();
    return result;
  }, "已提交候选链接检测");

  return (
    <section className="candidate-section">
      <div className="panel-head">
        <h3>候选资源</h3>
        <div className="button-row">
          <button disabled={action.busy} onClick={refreshFromCatalog}>
            <RefreshCw size={15} />从资源库刷新
          </button>
          <button disabled={action.busy} onClick={checkAllLinks}>检测全部链接</button>
        </div>
      </div>
      <p className="muted">刷新仅重新匹配已入库的结构化资源，不会请求 PanSou、Telegram 或 115。</p>
      <ActionNotice feedback={action.feedback} />
      {!candidates.data?.length ? <Empty>资源库中暂无覆盖当前季集的候选</Empty> : candidates.data.map((item: any) => (
        <article className="candidate" key={item.id}>
          <div>
            <strong>{item.title}</strong>
            <p>
              {item.source} · {item.publishedAt || "发布时间未知"}
              {item.coverageKind === "season_pack"
                ? " · 整季资源，一次转存后自动分发"
                : item.coveredEpisodeCount > 1 ? ` · 覆盖 ${item.coveredEpisodeCount} 集` : ""}
            </p>
            <Status value={item.linkState || "unchecked"} label={item.linkState || "未检测"} />
          </div>
          <button
            className="primary"
            disabled={action.busy || item.linkState === "bad"}
            onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/tasks/${taskId}/select-candidate`, {
                candidateId: item.id,
                force: ["locked", "uncertain", "unsupported"].includes(item.linkState),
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

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, Play, RefreshCw } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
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
  const summary = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<any>("/api/v1/jobs/summary"),
    refetchInterval: document.hidden ? false : 3000,
  });
  const list = useQuery({
    queryKey: ["jobs", active],
    queryFn: () =>
      api<CursorPage<JobSummary>>(`/api/v1/jobs?module=${active}&limit=100`),
    refetchInterval: document.hidden ? false : 3000,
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
  const act = async (path: string) => {
    await post(path);
    void queryClient.invalidateQueries({ queryKey: ["jobs"] });
    void queryClient.invalidateQueries({ queryKey: ["job"] });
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
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>当前分类没有任务</Empty> : (
        <section className="job-list">
          {list.data.items.map((job) => (
            <article className="job-card" key={job.id}>
              <button className="job-card-main" onClick={() => {
                params.set("job", job.id); setParams(params);
              }}>
                <div className="job-title"><Status value={job.state} label={stateLabel(job.state)} /><strong>{job.title}</strong></div>
                <p>{job.stage || "等待执行"} · {job.source}</p>
                <div className="progress-row">
                  <progress max={100} value={job.progress?.percent ?? undefined} />
                  <span>{job.progress?.total != null ? `${job.progress.current}/${job.progress.total} ${job.progress.unit || ""}` : job.progress?.type === "indeterminate" ? "处理中" : ""}</span>
                </div>
              </button>
              <div className="job-actions">
                {job.canRetry && <button onClick={() => void act(`/api/v1/jobs/${job.id}/retry`)}><RefreshCw size={15} />重试</button>}
                {job.canCancel && <button onClick={() => void act(`/api/v1/jobs/${job.id}/cancel`)}><Pause size={15} />取消</button>}
              </div>
            </article>
          ))}
        </section>
      )}
      {jobId && (
        <Drawer title={detail.data?.title || "任务详情"} onClose={() => { params.delete("job"); params.delete("task"); params.delete("action"); setParams(params); }}>
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : (
            <div className="detail-stack">
              <div className="detail-hero">
                <Status value={detail.data.state} label={stateLabel(detail.data.state)} />
                <strong>{detail.data.stage || "—"}</strong>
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
                {detail.data.canRetry && <button className="primary" onClick={() => void act(`/api/v1/jobs/${detail.data.id}/retry`)}><RefreshCw size={16} />从失败阶段重试</button>}
                {detail.data.canCancel && <button onClick={() => void act(`/api/v1/jobs/${detail.data.id}/cancel`)}><Pause size={16} />安全取消</button>}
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

const pipeline = ["pending_search","searching","awaiting_selection","pending_transfer","transferring","pending_organize","organizing","pending_strm","generating_strm","pending_emby","awaiting_emby","completed"];
function PipelineSteps({ current }: { current?: string }) {
  const index = pipeline.indexOf(current || "");
  return <ol className="stepper">{pipeline.map((step, position) => <li className={position <= index ? "done" : ""} key={step}>{step.replaceAll("_", " ")}</li>)}</ol>;
}

function Candidates({ taskId, onDone }: { taskId: string; onDone: () => void }) {
  const candidates = useQuery({
    queryKey: ["candidates", taskId],
    queryFn: () => api<any[]>(`/api/v1/tasks/${taskId}/candidates`),
  });
  if (candidates.isLoading) return <Loading />;
  return <section className="candidate-section"><div className="panel-head"><h3>候选资源</h3><button onClick={() => void post(`/api/v1/tasks/${taskId}/candidates/check`).then(() => candidates.refetch())}>检测全部链接</button></div>{!candidates.data?.length ? <Empty>暂无候选资源</Empty> : candidates.data.map((item: any) => <article className="candidate" key={item.id}><div><strong>{item.title}</strong><p>{item.source} · {item.publishedAt || "发布时间未知"}</p><Status value={item.linkState || "unchecked"} label={item.linkState || "未检测"} /></div><button className="primary" disabled={item.linkState === "bad"} onClick={() => void post(`/api/v1/tasks/${taskId}/select-candidate`, { candidateId: item.id, force: ["locked","uncertain","unsupported"].includes(item.linkState) }).then(onDone)}>选择资源</button></article>)}</section>;
}

function formatTime(value?: string) {
  return value ? new Date(value).toLocaleString("zh-CN") : "—";
}

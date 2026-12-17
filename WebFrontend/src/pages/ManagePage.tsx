import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { useDecisionInbox } from "../features/jobs/decisionInbox";
import { api } from "../api";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { dateTimeLabel } from "../uiLabels";
import type { DashboardDrive, DashboardResponse, JobSummaryResponse, SystemStatus } from "../types";

const componentLabels: Record<string, string> = { database: "数据库", pipeline: "媒体流程", jobWorker: "作业执行器", scheduler: "定时计划", redirect: "重定向服务", redirectSupervisor: "重定向服务", telegram: "Telegram", job: "作业执行器", agentPlayback: "播放代理" };

export function ManagePage() {
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<DashboardResponse>("/api/v1/dashboard"), staleTime: 10_000 });
  const status = useQuery({ queryKey: ["system-status"], queryFn: () => api<SystemStatus>("/api/v1/system/status") });
  const jobs = useQuery({ queryKey: ["job-summary"], queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary"), staleTime: 10_000 });
  const components = Object.entries(status.data?.components || {});
  const connections = dashboard.data?.connections;
  const drives = (connections?.drives || connections?.pan115 || []).filter(drive => !drive.kind || drive.kind === "pan115");
  const configured = connections?.pansou?.configured;
  const counts = Object.values(jobs.data?.modules || {}).reduce(
    (total, item) => ({
      attention: total.attention + (item?.failed ?? 0) + (item?.waitingUser ?? 0),
      active: total.active + (item?.queued ?? 0) + (item?.running ?? 0),
    }),
    { attention: 0, active: 0 },
  );
  const inbox=useDecisionInbox("all",jobs.data?.decisionInbox===true);
  const attention = jobs.data?.decisionInbox ? inbox.data?.pages[0]?.total ?? 0 : jobs.data?.attentionCount ?? counts.attention;
  const recentImported = (dashboard.data?.recentImported || [])
    .filter(task => task.state === "completed" || task.state === "adopted").slice(0, 5);

  return <>
    <PageHeader title="系统状态" extra={(attention > 0 || counts.active > 0) && <div className="row-actions">
      {attention > 0 && <Link to="/jobs?state=attention" className="button-link">{attention} 个任务需要处理</Link>}
      {counts.active > 0 && <Link to="/jobs?state=running" className="button-link">{counts.active} 个任务运行或排队</Link>}
    </div>} />
    <div className="panel-stack">
      {jobs.error && <ErrorState error={jobs.error} />}
      <div className="system-status-grid">
        <section className="panel" aria-labelledby="service-status-heading">
          <div className="panel-head"><h2 id="service-status-heading">服务</h2></div>
          {status.isLoading ? <Loading /> : status.error ? <ErrorState error={status.error} /> : components.length > 0
            ? <div className="system-status-list">{components.map(([name, component]) => <article key={name} className="list-row">
              <div><strong>{componentLabels[name] || name}</strong>{component.lastError && <p>{component.lastError}</p>}</div>
              <Status value={component.disabled ? "warning" : component.ready ? "ok" : "failed"} label={component.disabled ? "已停用" : component.ready ? "正常" : "异常"} />
            </article>)}</div>
            : <p className="muted">服务状态未知。</p>}
        </section>
        <section className="panel" aria-labelledby="connection-status-heading">
          <div className="panel-head"><h2 id="connection-status-heading">连接</h2></div>
          {dashboard.isLoading ? <Loading /> : dashboard.error ? <ErrorState error={dashboard.error} /> : <div className="system-status-list">
            <article className="list-row">
              <strong>PanSou</strong>
              <Status value={configured ? "ok" : "warning"} label={configured === undefined ? "状态未知" : configured ? "已配置" : "未配置"} />
            </article>
            {drives.length > 0 ? drives.map(drive => <article className="list-row" key={drive.id}>
              <div><strong>{drive.name || "115 网盘"}</strong><p>队列 {drive.queueDepth ?? "未知"}</p></div>
              <Status {...driveStatus(drive)} />
            </article>) : <article className="list-row"><strong>115 网盘</strong><Status value="warning" label={connections ? "未配置" : "状态未知"} /></article>}
          </div>}
        </section>
      </div>
      {(!dashboard.error || dashboard.data) && <section className="panel" aria-labelledby="recent-imported-heading">
        <div className="panel-head">
          <h2 id="recent-imported-heading">最近入库</h2>
          {typeof dashboard.data?.stats?.importedRecently === "number" && <span className="muted">近 7 天 {dashboard.data.stats.importedRecently} 条</span>}
        </div>
        {dashboard.isLoading ? <Loading /> : recentImported.length > 0
          ? <div className="system-status-list">{recentImported.map((task, index) => <article className="list-row" key={task.id || index}>
            <div><strong>{task.title || "未命名媒体"}</strong><p>{task.season != null && task.episode != null && (task.season > 0 || task.episode > 0) ? `第 ${task.season} 季第 ${task.episode} 集` : "电影"}</p></div>
            <time dateTime={task.completedAt || task.updatedAt || undefined}>{dateTimeLabel(task.completedAt || task.updatedAt)}</time>
          </article>)}</div>
          : <Empty>暂无入库记录</Empty>}
      </section>}
    </div>
  </>;
}

function driveStatus(drive: DashboardDrive) {
  if (drive.credentialValid === false) return { value: "failed", label: "凭证失效" };
  if (drive.circuitState && drive.circuitState !== "closed") return { value: "warning", label: "熔断中" };
  if (!drive.credentialConfigured) return { value: "warning", label: "未配置 Cookie" };
  return drive.credentialValid === true ? { value: "ok", label: "正常" } : { value: "warning", label: "凭证待核验" };
}

import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { useDecisionInbox } from "../features/jobs/decisionInbox";
import { api } from "../api";
import { DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { dateTimeLabel } from "../uiLabels";
import { LogsPanel } from "./logsParts";
import type { DashboardDrive, DashboardResponse, JobSummaryResponse, SystemStatus } from "../types";

const componentLabels: Record<string, string> = { database: "数据库", pipeline: "媒体流程", jobWorker: "作业执行器", scheduler: "定时计划", redirect: "重定向服务", redirectSupervisor: "重定向服务", telegram: "Telegram", job: "作业执行器", agentPlayback: "播放代理" };

export function ManagePage() {
  const [params] = useSearchParams();
  if (params.get("view") === "logs") return <>
    <DetailBackLink to="/manage">返回系统状态</DetailBackLink>
    <PageHeader title="运行日志" />
    <LogsPanel />
  </>;
  return <SystemStatusPage />;
}

function SystemStatusPage() {
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<DashboardResponse>("/api/v1/dashboard"), staleTime: 10_000 });
  const status = useQuery({ queryKey: ["system-status"], queryFn: () => api<SystemStatus>("/api/v1/system/status") });
  const jobs = useQuery({ queryKey: ["job-summary"], queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary"), staleTime: 10_000 });
  const components = Object.entries(status.data?.components || {});
  const healthy = components.filter(([, item]) => item.ready && !item.disabled);
  const exceptions = components.filter(([, item]) => !item.ready || item.disabled);
  const connections = dashboard.data?.connections;
  const telegram = connections?.telegram;
  const lastSync = telegram?.lastSyncedAt;
  const stale = Boolean(telegram?.channelCount && lastSync && Date.now() - Date.parse(lastSync) > 30 * 60_000);
  const syncIssue = stale || telegram?.channelHealth === "error" || telegram?.channelHealth === "retrying";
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
    <PageHeader title="系统状态" extra={<div className="row-actions">
      <Link to="/manage?view=logs" className="button-link">
        {exceptions.some(([, item]) => !item.disabled) ? "查看异常日志" : "查看运行日志"}
      </Link>
      {attention > 0 && <Link to="/jobs?state=attention" className="button-link">{attention} 个任务需要处理</Link>}
      {counts.active > 0 && <Link to="/jobs?state=running" className="button-link">{counts.active} 个任务运行或排队</Link>}
    </div>} />
    <div className="panel-stack">
      {jobs.error && <ErrorState error={jobs.error} />}
      <div className="system-status-grid">
        <section className="panel" aria-labelledby="service-status-heading">
          <div className="panel-head"><h2 id="service-status-heading">服务</h2></div>
          {status.isLoading ? <Loading /> : status.error ? <ErrorState error={status.error} /> : components.length > 0
            ? <div className="system-status-list">
              {exceptions.map(([name, component]) => <article key={name} className="list-row">
                <strong>{componentLabels[name] || name}</strong>
                <Status value={component.disabled ? "warning" : "failed"} label={component.disabled ? "已停用" : "暂不可用"} />
              </article>)}
              {!!healthy.length && <details><summary>{healthy.length} 项服务可用</summary>
                <p>{healthy.map(([name]) => componentLabels[name] || name).join("、")}</p>
              </details>}
            </div>
            : <p className="muted">服务状态未知。</p>}
        </section>
        <section className="panel" aria-labelledby="connection-status-heading">
          <div className="panel-head"><h2 id="connection-status-heading">连接</h2></div>
          {dashboard.isLoading ? <Loading /> : dashboard.error ? <ErrorState error={dashboard.error} /> : <div className="system-status-list">
            {syncIssue && <article className="list-row">
              <div><strong>Telegram 频道未及时更新</strong><p>{lastSync ? `上次同步 ${dateTimeLabel(lastSync)}` : "暂无已确认的同步时间"}</p></div>
              <Link to="/config?tab=channels">查看频道</Link>
            </article>}
            <article className="list-row">
              <strong>PanSou</strong>
              <Status value={configured ? "ok" : "warning"} label={configured === undefined ? "状态未知" : configured ? "已配置" : "未配置"} />
            </article>
            {drives.length > 0 ? drives.map(drive => <article className="list-row" key={drive.id}>
              <div><strong>{drive.name || "115 网盘"}</strong>{(drive.queueDepth ?? 0) > 0 && <p>排队 {drive.queueDepth} 项</p>}</div>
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
  if (drive.circuitState && drive.circuitState !== "closed") return { value: "warning", label: "已暂停请求" };
  if (!drive.credentialConfigured) return { value: "warning", label: "未配置 Cookie" };
  return drive.credentialValid === true ? { value: "ok", label: "正常" } : { value: "warning", label: "凭证待核验" };
}

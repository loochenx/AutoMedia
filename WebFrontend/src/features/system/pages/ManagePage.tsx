import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { LogOut } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { useOptionalAuth } from "../../auth/AuthContext";
import { useDecisionInbox } from "../../jobs/decisionInbox";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, ErrorState, Loading, PageHeader, Status } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { LogsPanel } from "../components/logsParts";
import type { DashboardDrive, DashboardResponse, JobSummaryResponse, SystemStatus } from "../../../types";

const componentLabels: Record<string, string> = { database: "数据库", pipeline: "媒体流程", jobWorker: "作业执行器", scheduler: "定时计划", redirect: "重定向服务", redirectSupervisor: "重定向服务", telegram: "Telegram", job: "作业执行器", agentPlayback: "播放代理" };

export function ManagePage() {
  const [params] = useSearchParams();
  if (params.get("view") === "logs") return <SystemLogsPage />;
  return <SystemStatusPage />;
}

export function SystemLogsPage() {
  return <>
    <PageHeader title="运行日志" />
    <LogsPanel />
  </>;
}

export function SystemStatusPage() {
  const auth = useOptionalAuth();
  const sessionAction = useActionFeedback();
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
  const pansou = connections?.pansou;
  const configured = pansou?.configured;
  const checked = !!pansou?.lastCheckedAt && typeof pansou.healthy === "boolean";
  const counts = Object.values(jobs.data?.modules || {}).reduce(
    (total, item) => ({
      attention: total.attention + (item?.failed ?? 0) + (item?.waitingUser ?? 0),
      active: total.active + (item?.queued ?? 0) + (item?.running ?? 0),
    }),
    { attention: 0, active: 0 },
  );
  const inbox = useDecisionInbox("all", jobs.data?.decisionInbox === true);
  const attention = jobs.data?.decisionInbox ? inbox.data?.pages[0]?.total ?? 0 : jobs.data?.attentionCount ?? counts.attention;
  const recentImported = (dashboard.data?.recentImported || [])
    .filter(task => task.state === "completed" || task.state === "adopted").slice(0, 5);

  return <>
    <PageHeader title="系统状态" extra={<div className="row-actions">
      <Button asChild variant="outline"><Link to="/system/logs">
        {exceptions.some(([, item]) => !item.disabled) ? "查看异常日志" : "查看运行日志"}
      </Link></Button>
      {attention > 0 && <Button asChild variant="outline"><Link to="/jobs/inbox">{attention} 个任务需要处理</Link></Button>}
      {counts.active > 0 && <Button asChild variant="outline"><Link to="/jobs/queue?state=running">{counts.active} 个任务运行或排队</Link></Button>}
    </div>} />
    <ActionNotice feedback={sessionAction.feedback} />
    <div className="panel-stack">
      {jobs.error && <ErrorState error={jobs.error} />}
      <div className="system-status-grid">
        <CardSection aria-labelledby="service-status-heading">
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
        </CardSection>
        <CardSection aria-labelledby="connection-status-heading">
          <div className="panel-head"><h2 id="connection-status-heading">连接</h2></div>
          {dashboard.isLoading ? <Loading /> : dashboard.error ? <ErrorState error={dashboard.error} /> : <div className="system-status-list">
            {syncIssue && <article className="list-row">
              <div><strong>Telegram 频道未及时更新</strong>{lastSync && <p>上次同步 {dateTimeLabel(lastSync)}</p>}</div>
              <Button asChild variant="ghost"><Link to="/system/config/channels">查看频道</Link></Button>
            </article>}
            <article className="list-row">
              <div><strong>PanSou</strong>{checked && <p>上次检查 {dateTimeLabel(pansou?.lastCheckedAt)}</p>}</div>
              <Status value={checked ? pansou?.healthy ? "ok" : "failed" : "muted"} label={checked ?
                pansou?.healthy ? "上次检查可用" : "上次检查失败" : configured == null ? "状态未知" : configured ? "已配置，未核实连接" : "未配置"} />
            </article>
            {drives.length > 0 ? drives.map(drive => <article className="list-row" key={drive.id}>
              <div><strong>{drive.name || "115 网盘"}</strong>{drive.lastRequestAt && <p>上次请求 {dateTimeLabel(drive.lastRequestAt)}</p>}{(drive.queueDepth ?? 0) > 0 && <p>排队 {drive.queueDepth} 项</p>}</div>
              <Status {...driveStatus(drive)} />
            </article>) : <article className="list-row"><strong>115 网盘</strong><Status value="warning" label={connections ? "未配置" : "状态未知"} /></article>}
          </div>}
        </CardSection>
      </div>
      {!!recentImported.length && <CardSection aria-labelledby="recent-imported-heading">
        <div className="panel-head">
          <h2 id="recent-imported-heading">最近入库</h2>
        </div>
        <div className="system-status-list">{recentImported.map((task, index) => <article className="list-row" key={task.id || index}>
            <div><strong>{task.title || "未命名媒体"}</strong><p>{task.season != null && task.episode != null && (task.season > 0 || task.episode > 0) ? `第 ${task.season} 季第 ${task.episode} 集` : "电影"}</p></div>
            <time dateTime={task.completedAt || task.updatedAt || undefined}>{dateTimeLabel(task.completedAt || task.updatedAt)}</time>
          </article>)}</div>
      </CardSection>}
      {auth && <div className="manage-session">
        <Button variant="ghost" type="button" className="logout" disabled={sessionAction.busy} onClick={() => void sessionAction.run(auth.logout)}>
          <LogOut size={18} />退出登录
        </Button>
      </div>}
    </div>
  </>;
}

function driveStatus(drive: DashboardDrive) {
  if (drive.credentialValid === false) return { value: "failed", label: "凭证失效" };
  if (drive.circuitState && drive.circuitState !== "closed") return { value: "warning", label: "已暂停请求" };
  if (!drive.credentialConfigured) return { value: "warning", label: "未配置 Cookie" };
  return drive.credentialValid === true ? { value: "ok", label: "凭证已核验" } : { value: "warning", label: "凭证待核验" };
}

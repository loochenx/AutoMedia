import { useQuery } from "@tanstack/react-query";
import { Activity, CalendarClock, ChevronRight, ClipboardList, Database, Download, FolderInput, ScanSearch, Settings2 } from "lucide-react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { countdownLabel, dateTimeLabel, operationName } from "../uiLabels";
import type { DashboardDrive, DashboardResponse, JobSummaryResponse, SystemStatus } from "../types";

const componentLabels: Record<string, string> = { database: "数据库", pipeline: "媒体流程", jobWorker: "作业执行器", scheduler: "定时计划", redirect: "重定向服务", redirectSupervisor: "重定向服务", telegram: "Telegram", job: "作业执行器", agentPlayback: "播放代理" };
const groups = [
  { title: "资源与入库", items: [
    { to: "/resources", label: "资源检索", hint: "查找和筛选资源", icon: ScanSearch },
    { to: "/maintenance/temp-import", label: "人工入库", hint: "整理临时目录中的文件", icon: FolderInput },
    { to: "/maintenance/assets", label: "本地资产", hint: "查看文件和扫描状态", icon: Database },
  ] },
  { title: "系统与维护", items: [
    { to: "/dashboard", label: "概览", hint: "查看订阅进度和最近入库", icon: Activity },
    { to: "/maintenance", label: "计划与维护", hint: "管理定时计划和维护作业", icon: CalendarClock },
    { to: "/jobs?view=logs", label: "运行日志", hint: "查找日志和异常记录", icon: ClipboardList },
  ] },
  { title: "配置与更新", items: [
    { to: "/config", label: "配置中心", hint: "管理服务连接与运行参数", icon: Settings2 },
    { to: "/manage/updates", label: "系统更新", hint: "检查版本与更新服务", icon: Download },
  ] },
];

export function ManagePage() {
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<DashboardResponse>("/api/v1/dashboard") });
  const status = useQuery({ queryKey: ["system-status"], queryFn: () => api<SystemStatus>("/api/v1/system/status") });
  const jobs = useQuery({ queryKey: ["job-summary"], queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary") });
  const resources = dashboard.data?.resources;
  const checkable = Math.max(Number(resources?.resourceCount || 0) - Number(resources?.notCheckableCount || 0), 0);
  const refresh = dashboard.data?.connections?.pansou?.resourceRefresh;
  const drives = dashboard.data?.connections?.drives || dashboard.data?.connections?.pan115 || [];
  const components = status.data?.components || {};
  const queued = Object.values(jobs.data?.modules || {}).reduce((total, item) => total + Number(item?.queued || 0) + Number(item?.running || 0), 0);
  const configured = dashboard.data?.connections?.pansou?.configured;
  const connectionSummary = dashboard.isLoading ? "服务连接状态加载中" : dashboard.error ? "服务连接状态查询失败" : typeof configured === "boolean" ? (configured ? "PanSou 已配置" : "PanSou 未配置") : "PanSou 状态未知";
  const jobSummary = jobs.isLoading ? "作业状态加载中" : jobs.error ? "作业状态查询失败" : !jobs.data?.modules ? "作业状态未知" : queued ? `${queued} 个作业正在运行或排队` : "当前没有运行或排队中的作业";
  return <>
    <PageHeader title="管理" />
    <div className="manage-groups">{groups.map((group) => (
      <section className="manage-group" key={group.title}>
        <h2>{group.title}</h2>
        <div className="manage-link-list">{group.items.map(({ to, label, hint, icon: Icon }) => (
          <Link to={to} key={to}>
            <span className="manage-link-icon"><Icon size={18} aria-hidden="true" /></span>
            <div><strong>{label}</strong><p>{hint}</p></div>
            <ChevronRight size={16} aria-hidden="true" />
          </Link>
        ))}</div>
      </section>
    ))}</div>
    <section className="manage-service-status" aria-labelledby="service-status-heading">
      <div className="section-heading"><h2 id="service-status-heading">服务状态</h2></div>
      {status.isLoading ? <Loading /> : status.error ? <ErrorState error={status.error} /> : Object.keys(components).length ? <div className="manage-status-list">{Object.entries(components).map(([name, component]) => <article key={name} className="list-row"><div><strong>{componentLabels[name] || name}</strong><p>{component.lastError || (component.disabled ? "已停用" : component.ready ? "已就绪" : "未就绪")}</p></div><Status value={component.disabled ? "warning" : component.ready ? "ok" : "failed"} label={component.disabled ? "已停用" : component.ready ? "正常" : "异常"} /></article>)}</div> : <p className="muted">服务状态未知。</p>}
      <p className="manage-status-summary"><span>{connectionSummary}</span> · <span>{jobSummary}</span></p>
    </section>
    <details className="secondary-details manage-runtime-details">
      <summary>资源与连接详情</summary>
      {dashboard.isLoading ? <Loading /> : dashboard.error ? <ErrorState error={dashboard.error} /> : <>
        <h3>资源刷新</h3>
        <dl className="detail-grid">
          <dt>最近刷新</dt><dd>{refresh?.lastCompletedAt ? dateTimeLabel(refresh.lastCompletedAt) : "暂无记录"}</dd>
          <dt>刷新队列</dt><dd>{refresh?.queueDepth ?? "未知"}{refresh?.rateLimitedUntil ? " · 限流中" : ""}</dd>
          <dt>可用资源</dt><dd>{checkable ? `${resources?.availableCount || 0} / ${checkable} 条` : "暂无可检测资源"}{resources?.uncheckedCount ? ` · ${resources.uncheckedCount} 条待检测` : ""}</dd>
          <dt>近 7 天入库</dt><dd>{dashboard.data?.stats?.importedRecently ?? "未知"}</dd>
          <dt>下次计划</dt><dd>{dashboard.data?.nextRun ? `${operationName(dashboard.data.nextRun.id)} · ${countdownLabel(dashboard.data.nextRun.at)}` : "没有启用中的定时计划"}</dd>
        </dl>
        <h3>115 网盘</h3>
        {drives.length ? <div className="list">{drives.filter(drive => !drive.kind || drive.kind === "pan115").map(drive => <article className="list-row" key={drive.id}><div><strong>{drive.name || "115 网盘"}</strong><p>队列 {drive.queueDepth ?? "未知"}</p></div><Status {...driveStatus(drive)} /></article>)}</div> : <p className="muted">尚未配置 115 网盘</p>}
      </>}
    </details>
  </>;
}

function driveStatus(drive: DashboardDrive) {
  if (drive.credentialValid === false) return { value: "failed", label: "凭证失效" };
  if (drive.circuitState && drive.circuitState !== "closed") return { value: "warning", label: "熔断中" };
  if (!drive.credentialConfigured) return { value: "warning", label: "未配置 Cookie" };
  return drive.credentialValid === true ? { value: "ok", label: "正常" } : { value: "warning", label: "凭证待核验" };
}

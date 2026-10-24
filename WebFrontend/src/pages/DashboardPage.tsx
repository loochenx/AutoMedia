import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ArrowRight, Plus } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import type { DashboardResponse, JobSummaryResponse, SubscriptionListItem } from "../types";
import { dateTimeLabel } from "../uiLabels";
import { subscriptionSegment } from "./SubscriptionsPage";

type ImportedTask = { id?: string; title?: string; season?: number | null; episode?: number | null; completedAt?: string | null; updatedAt?: string | null; state?: string };

function episodeLabel(task: ImportedTask) {
  if (task.season == null || task.episode == null || task.season === 0) return "电影";
  return `第 ${task.season} 季第 ${task.episode} 集`;
}

function subscriptionProgress(item: SubscriptionListItem) {
  if (item.enabled === false) return { label: "已暂停", value: "warning" };
  const segment = subscriptionSegment(item);
  if (segment === "done") return { label: "订阅完成", value: "ok" };
  if (segment === "missing") {
    return typeof item.missingCount === "number" && item.missingCount > 0
      ? { label: `缺 ${item.missingCount} 集`, value: "warning" }
      : { label: "缺集待核对", value: "warning" };
  }
  return item.activeTaskCount ? { label: `${item.activeTaskCount} 个任务进行中`, value: "ok" } : { label: "追更中", value: "ok" };
}

/** 首页只显示用户下一步会做的事；运行细节留给“管理”。 */
export function DashboardPage() {
  const navigate = useNavigate();
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<DashboardResponse>("/api/v1/dashboard"), refetchInterval: () => document.hidden ? false : 30_000 });
  const jobs = useQuery({ queryKey: ["job-summary"], queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary"), refetchInterval: () => document.hidden ? false : 15_000 });
  const subscriptions = useQuery({ queryKey: ["subscriptions", false], queryFn: () => api<SubscriptionListItem[]>("/api/v1/subscriptions") });

  const modules = jobs.data?.modules || {};
  const attention = Object.values(modules).reduce((total, module) => ({ failed: total.failed + Number(module?.failed || 0), waitingUser: total.waitingUser + Number(module?.waitingUser || 0) }), { failed: 0, waitingUser: 0 });
  const attentionItems = [
    attention.failed ? { label: `${attention.failed} 个任务失败`, to: "/jobs?state=attention" } : null,
    attention.waitingUser ? { label: `${attention.waitingUser} 个任务等待人工`, to: "/jobs?state=attention" } : null,
  ].filter((item): item is { label: string; to: string } => item !== null);
  const tracked = (subscriptions.data || []).filter((item) => !item.archivedAt).sort((left, right) => {
    const priority = (item: SubscriptionListItem) => item.enabled === false ? 3 : subscriptionSegment(item) === "missing" ? 0 : item.activeTaskCount ? 1 : 2;
    return priority(left) - priority(right);
  }).slice(0, 4);
  const recentImported = (dashboard.data?.recentImported || [])
    .filter((task) => task.state === "completed" || task.state === "adopted").slice(0, 5);

  return <>
    <PageHeader title="首页" actions={[{ key: "add-subscription", label: "添加订阅", icon: <Plus size={16} />, primary: true, onSelect: () => navigate("/subscriptions/add") }]} />
    {(attentionItems.length > 0 || jobs.error) && <section className="dashboard-attention" aria-labelledby="attention-heading">
      <div className="section-heading"><h2 id="attention-heading">需要处理</h2></div>
      {jobs.error ? <ErrorState error={jobs.error} /> : <div className="dashboard-action-list">{attentionItems.map((item) => <button key={item.label} type="button" onClick={() => navigate(item.to)}><AlertTriangle size={17} /><span>{item.label}</span><ArrowRight size={16} /></button>)}</div>}
    </section>}
    <section className="dashboard-section" aria-labelledby="subscription-progress-heading">
      <div className="section-heading"><h2 id="subscription-progress-heading">订阅进度</h2><button type="button" onClick={() => navigate("/subscriptions")}>查看全部</button></div>
      {subscriptions.isLoading ? <Loading /> : subscriptions.error ? <ErrorState error={subscriptions.error} /> : tracked.length ? <div className="dashboard-list">{tracked.map((item) => {
        const progress = subscriptionProgress(item);
        return <button className="dashboard-row" type="button" key={item.id} onClick={() => navigate(`/subscriptions/${encodeURIComponent(item.id)}`)}><div><strong>{item.title}</strong><p>{item.kind === "movie" ? "电影" : (item.season == null ? "整剧" : `第 ${item.season} 季`)}</p></div><Status value={progress.value} label={progress.label} /></button>;
      })}</div> : <Empty>还没有订阅，添加后会在这里显示进度。</Empty>}
    </section>
    <section className="dashboard-section" aria-labelledby="recent-imported-heading">
      <div className="section-heading"><h2 id="recent-imported-heading">最近入库</h2></div>
      {dashboard.isLoading ? <Loading /> : dashboard.error ? <ErrorState error={dashboard.error} /> : recentImported.length ? <div className="dashboard-list">{recentImported.map((task, index) => <article className="dashboard-row" key={task.id || `${task.title}-${index}`}><div><strong>{task.title || "未命名媒体"}</strong><p>{episodeLabel(task)} · {dateTimeLabel(task.completedAt || task.updatedAt)}</p></div><Status value="ok" label="已入库" /></article>)}</div> : <Empty>暂无已入库记录。</Empty>}
    </section>
  </>;
}

import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, Ban, CircleCheck, CircleHelp, Database, Search } from "lucide-react";
import { useEffect } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Empty, ErrorState, ImeInput, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { CursorPage, ResourceListItem } from "../types";
import { linkStateLabel, sourceLabel } from "../uiLabels";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { resourceDate, resourceKind, transferLabel } from "./resourceParts";

type ResourceStats = {
  resourceCount: number;
  availableCount: number;
  uncheckedCount: number;
  suspectedCount: number;
  permanentInvalidCount: number;
  latestResourceAt?: string | null;
  latestResourceProvider?: string | null;
  latestTelegramSyncAt?: string | null;
  transferTypeCounts?: Record<string, number>;
  notCheckableCount?: number;
};

type TelegramStats = {
  channelCount?: number;
  channelHealth?: "ok" | "retrying" | "error";
  lastSyncedAt?: string | null;
};

export function ResourcesPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [filters, update] = useFilters({ query: "", cloudType: "", transferType: "", provider: "", linkState: "" });
  const cursor = params.get("cursor") || "";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and older links.
  const legacyId = params.get("id");
  const qs = new URLSearchParams({ ...filters, sort: "latest_published", limit: "50" });
  if (cursor) qs.set("cursor", cursor);
  const stats = useQuery({
    queryKey: ["resource-stats"],
    queryFn: () => api<ResourceStats>("/api/v1/resources/stats"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const telegram = useQuery({
    queryKey: ["telegram-resource-freshness"],
    queryFn: () => api<TelegramStats>("/api/v1/telegram/stats"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const list = useQuery({
    queryKey: ["resources", qs.toString()],
    queryFn: () => api<CursorPage<ResourceListItem>>(`/api/v1/resources?${qs}`),
    refetchInterval: () => document.hidden || Boolean(cursor) ? false : 30_000,
  });

  useEffect(() => {
    // setSearchParams navigates even when it returns the params unchanged, so
    // running this while a legacy "?id=" URL is redirecting would replace the
    // redirect with the list URL again.
    if (legacyId) return;
    setParams((current) => {
      if (!["accessCode", "sourceState", "sort"].some((key) => current.has(key))) return current;
      const next = new URLSearchParams(current);
      next.delete("accessCode");
      next.delete("sourceState");
      next.delete("sort");
      next.delete("cursor");
      return next;
    }, { replace: true });
  }, [setParams, legacyId]);

  const telegramLastSync = telegram.data?.lastSyncedAt || stats.data?.latestTelegramSyncAt;
  const telegramStale = Boolean(
    telegram.data?.channelCount
    && telegramLastSync
    && Date.now() - Date.parse(telegramLastSync) > 30 * 60 * 1000,
  );
  const telegramUnhealthy = telegram.data?.channelHealth === "error"
    || telegram.data?.channelHealth === "retrying"
    || telegramStale;
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };
  const openResource = (resourceId: string) => {
    navigate(detailUrl("/resources", resourceId, params));
  };

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/resources", params)} />;

  return (
    <>
      <PageHeader title="网络资源库" />
      {telegramUnhealthy && (
        <aside className="global-alert warning" role="alert">
          <AlertTriangle size={18} aria-hidden="true" />
          <div>
            Telegram 同步异常
            {stats.data?.latestResourceAt ? `，资源更新停留在 ${shortDateTime(stats.data.latestResourceAt)}` : ""}
          </div>
          <button type="button" onClick={() => navigate("/config?section=services&tab=telegram")}>检查 Telegram</button>
        </aside>
      )}
      {stats.error && <ErrorState error={stats.error} />}
      <section className="stat-grid compact">
        <Stat label="资源总数" value={stats.error ? "—" : stats.data?.resourceCount ?? 0} icon={<Database size={16} />} />
        <Stat label="当前可用" value={stats.error ? "—" : stats.data?.availableCount ?? 0} tone="success" icon={<CircleCheck size={16} />} />
        <Stat label="待检测 / 复核" value={stats.error ? "—" : (stats.data?.uncheckedCount || 0) + (stats.data?.suspectedCount || 0)} tone="warning" icon={<CircleHelp size={16} />} />
        <Stat label="永久失效" value={stats.error ? "—" : stats.data?.permanentInvalidCount ?? 0} tone="danger" icon={<Ban size={16} />} />
      </section>
      <div className="filter-bar resource-filters">
        <label className="filter-search"><Search size={16} /><ImeInput value={filters.query} onChange={(event) => update("query", event.target.value)} placeholder="标题或分享链接" /></label>
        <select aria-label="网盘类型" value={filters.cloudType} onChange={(event) => update("cloudType", event.target.value)}><option value="">全部网盘</option><option value="115">115 网盘</option></select>
        <select aria-label="传输类型" value={filters.transferType} onChange={(event) => update("transferType", event.target.value)}><option value="">全部类型</option><option value="share">115 分享</option><option value="ed2k">电驴</option><option value="magnet">磁力</option></select>
        <select aria-label="资源来源" value={filters.provider} onChange={(event) => update("provider", event.target.value)}><option value="">全部来源</option><option value="pansou">PanSou</option><option value="telegram">Telegram</option></select>
        <select aria-label="链接状态" value={filters.linkState} onChange={(event) => update("linkState", event.target.value)}><option value="">全部状态</option><option value="ok">可用</option><option value="unchecked">待检测</option><option value="suspected_invalid">疑似失效</option><option value="permanent_invalid">永久失效</option></select>
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty hint="资源来自 PanSou 检索与 Telegram 频道索引，换个筛选条件再看看。">没有符合条件的资源</Empty> : (
        <ResourceResults items={list.data.items} onOpen={openResource} />
      )}
      {list.data?.nextCursor && <div className="pagination"><button onClick={() => updateParams((next) => next.set("cursor", list.data!.nextCursor!))}>下一页</button></div>}
    </>
  );
}

function ResourceResults({ items, onOpen }: { items: ResourceListItem[]; onOpen: (id: string) => void }) {
  return (
    <>
      <div className="resource-table-wrap">
        <table className="resource-data-table">
          <thead><tr><th>资源</th><th>传输方式</th><th>媒体类型</th><th>来源</th><th>状态</th><th>发布时间</th></tr></thead>
          <tbody>{items.map((item) => (
            <tr key={item.id}>
              <td><button className="resource-name-button" onClick={() => onOpen(item.id)} title={item.displayName || item.title}>{resourceName(item)}</button></td>
              <td>{item.transferLabel || transferLabel(item.transferType)}</td>
              <td>{resourceKind(item.structuredKind)}</td>
              <td><span className="resource-source">{sourceSummary(item)}</span></td>
              <td><Status value={item.linkState} label={linkStateLabel(item.linkState)} /></td>
              <td><time>{resourceDate(item.latestPublishedAt)}</time></td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      <section className="resource-mobile-list">{items.map((item) => (
        <button className="resource-mobile-card" key={item.id} onClick={() => onOpen(item.id)}>
          <strong>{resourceName(item)}</strong>
          <span>{item.transferLabel || transferLabel(item.transferType)} · {resourceKind(item.structuredKind)} · {sourceSummary(item)}</span>
          <div><Status value={item.linkState} label={linkStateLabel(item.linkState)} /><time>{resourceDate(item.latestPublishedAt)}</time></div>
        </button>
      ))}</section>
    </>
  );
}

function resourceName(item: ResourceListItem) {
  return item.compactDisplayName || item.displayName || item.displayTitle || item.title;
}

function sourceSummary(item: ResourceListItem) {
  const sources = (item.providers || []).map((provider) => sourceLabel(provider)).join(" · ") || "未知来源";
  return `${sources} · ${item.sourceCount} 个`;
}

function shortDateTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "未知时间";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

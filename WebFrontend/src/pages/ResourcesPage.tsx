import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { AlertTriangle, Ban, CircleCheck, CircleHelp, Database } from "lucide-react";
import { useEffect } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Empty, ErrorState, FilterBar, Loading, LoadMore, PageHeader, Stat, Status } from "../components/UI";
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
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and older links.
  const legacyId = params.get("id");
  const qs = new URLSearchParams({ ...filters, sort: "latest_published", limit: "50" });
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
  // 加载过的页留在 react-query 的缓存里，所以进详情再返回时整张列表还在，
  // 不用像以前那样把游标写进地址栏再原样带回来。
  const list = useInfiniteQuery({
    queryKey: ["resources", qs.toString()],
    initialPageParam: "",
    queryFn: ({ pageParam }) => {
      const page = new URLSearchParams(qs);
      if (pageParam) page.set("cursor", String(pageParam));
      return api<CursorPage<ResourceListItem>>(`/api/v1/resources?${page}`);
    },
    getNextPageParam: (last) => last.nextCursor || undefined,
    // 轮询会把已加载的每一页都重拉一遍。翻过一次之后就停掉：多出来的那几页
    // 不值得每 30 秒重来一次，何况列表还会在脚下重排。
    refetchInterval: (query) => document.hidden || (query.state.data?.pages.length || 0) > 1
      ? false
      : 30_000,
  });
  const items = list.data?.pages.flatMap((page) => page.items) || [];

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
  const openResource = (resourceId: string) => {
    navigate(detailUrl("/resources", resourceId, params));
  };

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/resources", params)} />;

  return (
    <>
      <PageHeader title="资源检索" />
      {telegramUnhealthy && (
        <aside className="global-alert warning" role="alert">
          <AlertTriangle size={18} aria-hidden="true" />
          <div>
            Telegram 同步异常
            {stats.data?.latestResourceAt ? `，资源更新停留在 ${shortDateTime(stats.data.latestResourceAt)}` : ""}
          </div>
          <button type="button" onClick={() => navigate("/config?tab=channels")}>检查资源频道</button>
        </aside>
      )}
      {stats.error && <ErrorState error={stats.error} />}
      <section className="stat-grid compact">
        <Stat label="资源总数" value={stats.error ? "—" : stats.data?.resourceCount ?? 0} icon={<Database size={16} />} />
        <Stat label="当前可用" value={stats.error ? "—" : stats.data?.availableCount ?? 0} tone="success" icon={<CircleCheck size={16} />} />
        <Stat label="待检测 / 复核" value={stats.error ? "—" : (stats.data?.uncheckedCount || 0) + (stats.data?.suspectedCount || 0)} tone="warning" icon={<CircleHelp size={16} />} />
        <Stat label="永久失效" value={stats.error ? "—" : stats.data?.permanentInvalidCount ?? 0} tone="danger" icon={<Ban size={16} />} />
      </section>
      <FilterBar
        search={{
          value: filters.query,
          placeholder: "标题或分享链接",
          onChange: (value) => update("query", value),
        }}
        filters={[
          { key: "cloudType", label: "网盘类型", value: filters.cloudType, onChange: (value) => update("cloudType", value), options: [["", "全部网盘"], ["115", "115 网盘"]] },
          { key: "transferType", label: "传输类型", value: filters.transferType, onChange: (value) => update("transferType", value), options: [["", "全部类型"], ["share", "115 分享"], ["ed2k", "电驴"], ["magnet", "磁力"]] },
          { key: "provider", label: "资源来源", value: filters.provider, onChange: (value) => update("provider", value), options: [["", "全部来源"], ["pansou", "PanSou"], ["telegram", "Telegram"]] },
          { key: "linkState", label: "链接状态", value: filters.linkState, onChange: (value) => update("linkState", value), options: [["", "全部状态"], ["ok", "可用"], ["unchecked", "待检测"], ["suspected_invalid", "疑似失效"], ["permanent_invalid", "永久失效"]] },
        ]}
      />
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !items.length ? <Empty hint="资源来自 PanSou 检索与 Telegram 频道索引，换个筛选条件再看看。">没有符合条件的资源</Empty> : (
        <ResourceResults items={items} onOpen={openResource} />
      )}
      <LoadMore
        loaded={items.length}
        total={list.data?.pages[0]?.total}
        loading={list.isFetchingNextPage}
        onMore={list.hasNextPage ? () => void list.fetchNextPage() : undefined}
      />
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

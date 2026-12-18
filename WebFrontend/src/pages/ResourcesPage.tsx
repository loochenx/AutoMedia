import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { AlertTriangle, Ban, CircleCheck, CircleHelp, Database } from "lucide-react";
import { useEffect } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Dialog, Empty, ErrorState, FilterBar, Loading, LoadMore, PageHeader, Stat, Status } from "../components/UI";
import { useDebouncedValue, useFilters } from "../hooks";
import type { CursorPage, DashboardResponse, ResourceListItem, ResourceStats } from "../types";
import { dateTimeLabel, linkStateLabel, sourceLabel } from "../uiLabels";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { ResourceStorageNav, ResourceStoragePage } from "./ResourceStoragePage";
import { MessageIntakeDialog } from "./messageIntake";
import { resourceDate, resourceKind, transferLabel } from "./resourceParts";

type TelegramStats = {
  channelCount?: number;
  channelHealth?: "ok" | "retrying" | "error";
  lastSyncedAt?: string | null;
};

export function ResourcesPage() {
  const [params] = useSearchParams();
  const view=params.get("view");
  if (params.get("action")!=="message" && (view==="files" || view==="recycle" || view==="transfers")) {
    return <ResourceStoragePage key={view} view={view}/>;
  }
  return <ResourceSearchPage/>;
}

function ResourceSearchPage() {
  const navigate = useNavigate();
  const { state: origin } = useLocation();
  const [params, setParams] = useSearchParams();
  const [filters, update, reset] = useFilters({ query: "", cloudType: "", transferType: "", provider: "", linkState: "" });
  const hasFilters = Object.values(filters).some(Boolean);
  const legacyId = params.get("id");
  const keyword = useDebouncedValue(filters.query);
  const qs = new URLSearchParams({ ...filters, query: keyword, sort: "latest_published", limit: "50" });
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
  const { data: refresh } = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<DashboardResponse>("/api/v1/dashboard"),
    staleTime: 10_000,
    select: dashboard => dashboard.connections?.pansou?.resourceRefresh,
  });
  const list = useInfiniteQuery({
    queryKey: ["resources", qs.toString()],
    initialPageParam: "",
    queryFn: ({ pageParam, signal }) => {
      const page = new URLSearchParams(qs);
      if (pageParam) page.set("cursor", String(pageParam));
      return api<CursorPage<ResourceListItem>>(`/api/v1/resources?${page}`, { signal });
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

  const setAction = (next: string | null) => setParams((current) => {
    const value = new URLSearchParams(current);
    if (next) value.set("action", next);
    else value.delete("action");
    // 关掉弹窗就得把它在地址里存的那点位置一起带走：这一批要挑哪几部、当前
    // 挑到哪一部、读的是哪次扫描。留着的话，下次点开会直接落回挑集那一屏。
    if (!next) ["works", "sub", "scan", "batchScan", "intakeOp", "packOp"].forEach((name) => value.delete(name));
    return value;
  });

  const closeIntake = () => typeof origin?.gapSearch === "string"
    ? navigate({ pathname: "/subscriptions/gaps", search: origin.gapSearch }, { replace: true })
    : setAction(null);
  if (legacyId) return <Navigate replace to={legacyDetailUrl("/resources", params)} />;

  return (
    <>
      <ResourceStorageNav/>
      <PageHeader
        title="资源检索"
        actions={[{
          key: "external-sources",
          label: "外部来源",
          onSelect: () => navigate("/config?tab=sources"),
        }]}
      />
      {telegramUnhealthy && (
        <aside className="global-alert warning" role="alert">
          <AlertTriangle size={18} aria-hidden="true" />
          <div>
            Telegram 来源可能缺少最新资源
            {telegramLastSync ? `，上次同步 ${shortDateTime(telegramLastSync)}` : ""}
          </div>
          <button type="button" onClick={() => navigate("/config?tab=channels")}>检查资源频道</button>
        </aside>
      )}
      <FilterBar
        search={{
          value: filters.query,
          placeholder: "标题或分享链接",
          onChange: (value) => update("query", value),
        }}
        filters={[
          { key: "cloudType", segmented: true, label: "网盘类型", value: filters.cloudType, onChange: (value) => update("cloudType", value), options: [["", "全部网盘"], ["115", "115 网盘"]] },
          { key: "transferType", segmented: true, label: "传输类型", value: filters.transferType, onChange: (value) => update("transferType", value), options: [["", "全部类型"], ["share", "115 分享"], ["ed2k", "电驴"], ["magnet", "磁力"]] },
          { key: "provider", segmented: true, label: "资源来源", value: filters.provider, onChange: (value) => update("provider", value), options: [["", "全部来源"], ["pansou", "PanSou"], ["telegram", "Telegram"], ["torznab", sourceLabel("torznab")], ["rss", sourceLabel("rss")]] },
          { key: "linkState", segmented: true, label: "链接状态", value: filters.linkState, onChange: (value) => update("linkState", value), options: [["", "全部状态"], ["ok", "可用"], ["unchecked", "待检测"], ["suspected_invalid", "疑似失效"], ["permanent_invalid", "永久失效"]] },
        ]}
        showApplied
      />
      <details className="secondary-details resource-statistics">
        <summary>资源统计</summary>
        {stats.error ? <ErrorState error={stats.error} /> : stats.isLoading ? <Loading /> : <div className="stat-grid compact">
          <Stat label="资源总数" value={stats.data?.resourceCount ?? 0} icon={<Database size={16} />} />
          <Stat label="当前可用" value={stats.data?.availableCount ?? 0} tone="success" icon={<CircleCheck size={16} />} />
          <Stat label="待检测 / 复核" value={(stats.data?.uncheckedCount || 0) + (stats.data?.suspectedCount || 0)} tone="warning" icon={<CircleHelp size={16} />} />
          <Stat label="永久失效" value={stats.data?.permanentInvalidCount ?? 0} tone="danger" icon={<Ban size={16} />} />
        </div>}
        {refresh && <p className="resource-refresh-meta muted">
          最近刷新 {refresh.lastCompletedAt ? dateTimeLabel(refresh.lastCompletedAt) : "暂无记录"}
          {refresh.queueDepth != null && ` · 队列 ${refresh.queueDepth}`}
          {refresh.rateLimitedUntil && Date.parse(refresh.rateLimitedUntil) > Date.now() && ` · 限流至 ${dateTimeLabel(refresh.rateLimitedUntil)}`}
        </p>}
      </details>
      {list.isLoading ? <Loading /> : !list.data && list.error ? <ErrorState error={list.error} /> : !items.length ? <Empty action={hasFilters
        ? <button type="button" onClick={reset}>清除筛选</button>
        : <button type="button" onClick={() => navigate("/config?tab=sources")}>查看外部来源</button>}>
        {hasFilters ? "没有匹配的资源" : "暂无资源"}
      </Empty> : (
        <ResourceResults items={items} onOpen={openResource} />
      )}
      <LoadMore
        loaded={items.length}
        total={list.data?.pages[0]?.total}
        loading={list.isFetchingNextPage}
        failed={list.isFetchNextPageError}
        onMore={list.hasNextPage ? () => void list.fetchNextPage() : undefined}
      />
      {params.get("action") === "message" && (
        <Dialog
          title="批量补集"
          // 第一屏要做的就是把消息贴进来，焦点先落在那个框上。
          initialFocus="#message-text"
          onClose={closeIntake}
        >
          <MessageIntakeDialog
            onClose={closeIntake}
            onDone={async () => { await list.refetch(); }}
          />
        </Dialog>
      )}
    </>
  );
}

function ResourceResults({ items, onOpen }: { items: ResourceListItem[]; onOpen: (id: string) => void }) {
  const sameName = new Map<string, number>();
  for (const item of items) sameName.set(resourceName(item), (sameName.get(resourceName(item)) || 0) + 1);
  const ordinal = new Map<string, number>();
  const names = items.map(item => {
    const name = resourceName(item);
    if ((sameName.get(name) || 0) < 2) return name;
    const n = (ordinal.get(name) || 0) + 1; ordinal.set(name, n);
    const raw = item.displayName;
    return (raw && raw !== name ? raw : name) + " · 来源条目 " + n;
  });
  return (
    <div className="resource-list">
      {/* 列头只对看得见的人有意义。每一行的内容自己会说话——转存、剧集、可用、
          一个日期——读屏再把列名念一遍，每行就多出六个词。 */}
      <div className="resource-head" aria-hidden="true">
        <span>资源</span>
        <span>传输方式</span>
        <span>媒体类型</span>
        <span>来源</span>
        <span>状态</span>
        <span>发布时间</span>
      </div>
      {items.map((item, index) => (
        <button
          className="resource-row"
          key={item.id}
          title={item.displayName || item.title}
          onClick={() => onOpen(item.id)}
        >
          <strong>{names[index]}</strong>
          <span className="resource-transfer">{item.transferLabel || transferLabel(item.transferType)}</span>
          <span className="resource-kind">{resourceKind(item.structuredKind)}</span>
          <span className="resource-source">{sourceSummary(item)}</span>
          {item.linkState !== "unchecked" ? <Status value={item.linkState} label={linkStateLabel(item.linkState)} /> : <span aria-label="链接尚未检测">—</span>}
          <time>{resourceDate(item.latestPublishedAt)}</time>
        </button>
      ))}
    </div>
  );
}

function resourceName(item: ResourceListItem) {
  return item.compactDisplayName || item.displayName || item.displayTitle || item.title;
}

function sourceSummary(item: ResourceListItem) {
  const sources = (item.providers || []).map((provider) => sourceLabel(provider)).join(" · ") || "未知来源";
  return item.sourceCount > 1 ? `${sources} · ${item.sourceCount} 个来源` : sources;
}

function shortDateTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "未知时间";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

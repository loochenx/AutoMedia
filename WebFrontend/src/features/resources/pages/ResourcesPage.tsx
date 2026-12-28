import { AlertBanner } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { useLayoutEffect } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { Dialog, Empty, ErrorState, FilterBar, Loading, LoadMore, PageHeader, Status } from "../../../shared/ui";
import { useDebouncedValue, useFilters } from "../../../hooks";
import type { CursorPage, ResourceListItem, ResourceStats } from "../../../types";
import { linkStateLabel, sourceLabel } from "../../../uiLabels";
import { useIgnoreDraftParams } from "../../../app/navigation/DraftContext";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { listUrl, detailUrl, legacyDetailUrl } from "../../../shared/lib/detailNav";
import { MessageIntakeDialog } from "../components/messageIntake";
import { resourceDate, resourceKind, transferLabel } from "../model/resourceParts";

type TelegramStats = {
  channelCount?: number;
  channelHealth?: "ok" | "retrying" | "error";
  lastSyncedAt?: string | null;
};

const obsoleteFilters = ["accessCode", "sourceState", "sort"];

export function ResourcesPage() {
  const [params] = useSearchParams();
  const view=params.get("view");
  if (params.get("action")!=="message" && (view==="files" || view==="recycle" || view==="transfers")) {
    const next = new URLSearchParams(params);
    next.delete("view");
    const batch = view === "transfers" ? next.get("batch") : null;
    if (batch) next.delete("batch");
    const path = batch ? `/resources/transfers/${encodeURIComponent(batch)}` : `/resources/${view}`;
    const qs = next.toString();
    return <Navigate replace to={qs ? `${path}?${qs}` : path} />;
  }
  return <ResourceSearchPage/>;
}

function ResourceSearchPage() {
  const navigate = useNavigate();
  const { state: origin, hash } = useLocation();
  const [params, setParams] = useSearchParams();
  useIgnoreDraftParams(["intakeOp", "packOp"], params.get("action") === "message");
  const [filters, update, reset, applyFilters] = useFilters({ query: "", cloudType: "", transferType: "", provider: "", linkState: "" });
  const hasFilters = Object.values(filters).some(Boolean);
  const legacyId = params.get("id");
  const keyword = useDebouncedValue(filters.query);
  const qs = new URLSearchParams({ ...filters, query: keyword, sort: "latest_published", limit: "50" });
  const telegram = useQuery({
    queryKey: ["telegram-resource-freshness"],
    queryFn: ({signal}) => api<TelegramStats>("/api/v1/telegram/stats", {signal}),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const needsFallback = !!telegram.data?.channelCount && !telegram.data.lastSyncedAt;
  const stats = useQuery({
    queryKey: ["resource-stats"],
    queryFn: ({signal}) => api<ResourceStats>("/api/v1/resources/stats", {signal}),
    enabled: needsFallback,
    refetchInterval: () => !needsFallback || document.hidden ? false : 30_000,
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

  useLayoutEffect(() => {
    // A same-URL replace still writes browser history and can undo Back.
    // Normalize only legacy list URLs, before paint, not after a user navigation.
    if (legacyId || !obsoleteFilters.some((key) => params.has(key))) return;
    const next = new URLSearchParams(params);
    [...obsoleteFilters, "cursor"].forEach((key) => next.delete(key));
    void navigate({ search: next.toString(), hash }, { replace: true, state: origin });
  }, [hash, legacyId, navigate, origin, params]);

  const telegramLastSync = telegram.data?.lastSyncedAt || stats.data?.latestTelegramSyncAt;
  const telegramStale = Boolean(
    telegram.data?.channelCount
    && telegramLastSync
    && Date.now() - Date.parse(telegramLastSync) > 30 * 60 * 1000,
  );
  const telegramUnhealthy = telegram.data?.channelHealth === "error"
    || telegram.data?.channelHealth === "retrying"
    || telegramStale;
  const position = usePosterListReturn(listUrl("/resources",params), items.length, ["resources",qs.toString()]);
  const openResource = (resourceId: string) => {
    position.open(resourceId, detailUrl("/resources", resourceId, params));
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
      <PageHeader
        title="资源检索"
        actions={items.length ? [{
          key: "external-sources",
          overflow: true,
          label: "外部来源",
          onSelect: () => navigate("/system/config/sources"),
        }] : []}
      />
      {telegramUnhealthy && (
        <AlertBanner className="warning" role="alert">
          <AlertTriangle size={18} aria-hidden="true" />
          <div>
            Telegram 来源可能缺少最新资源
            {telegramLastSync ? `，上次同步 ${shortDateTime(telegramLastSync)}` : ""}
          </div>
          <Button variant="outline" type="button" onClick={() => navigate("/system/config/channels")}>检查资源频道</Button>
        </AlertBanner>
      )}
      <FilterBar
        onApplyFilters={applyFilters}
        search={{
          trackHistory: true,
          value: filters.query,
          placeholder: "标题或分享链接",
          onChange: (value, session) => update("query", value, session),
        }}
        filters={[
          { key: "cloudType", segmented: true, label: "网盘类型", value: filters.cloudType, onChange: (value) => update("cloudType", value), options: [["", "全部网盘"], ["115", "115 网盘"]] },
          { key: "transferType", segmented: true, label: "传输类型", value: filters.transferType, onChange: (value) => update("transferType", value), options: [["", "全部类型"], ["share", "115 分享"], ["ed2k", "电驴"], ["magnet", "磁力"]] },
          { key: "provider", segmented: true, label: "资源来源", value: filters.provider, onChange: (value) => update("provider", value), options: [["", "全部来源"], ["pansou", "PanSou"], ["telegram", "Telegram"], ["torznab", sourceLabel("torznab")], ["rss", sourceLabel("rss")]] },
          { key: "linkState", segmented: true, label: "链接状态", value: filters.linkState, onChange: (value) => update("linkState", value), options: [["", "全部状态"], ["ok", "可用"], ["unchecked", "待检测"], ["suspected_invalid", "疑似失效"], ["permanent_invalid", "永久失效"]] },
        ]}
        showApplied
      />
      {list.isLoading ? <Loading /> : !list.data && list.error ? <ErrorState error={list.error} /> : !items.length ? <Empty action={hasFilters
        ? <Button variant="outline" type="button" onClick={reset}>清除筛选</Button>
        : <Button variant="outline" type="button" onClick={() => navigate("/system/config/sources")}>查看外部来源</Button>}>
        {hasFilters ? "没有匹配的资源" : "暂无资源"}
      </Empty> : (
        <section ref={position.grid} aria-label="资源列表"><ResourceResults items={items} onOpen={openResource} /></section>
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
  const names = items.map(item => {
    const name = resourceName(item);
    return (sameName.get(name) || 0) > 1 ? item.title?.trim() || item.displayName || name : name;
  });
  const group = (labels: string[]) => {
    const rows = new Map<string, number[]>();
    items.forEach((item, index) => {
      const signature = JSON.stringify([labels[index], item.transferLabel || transferLabel(item.transferType),
        resourceKind(item.structuredKind), sourceSummary(item), linkStateLabel(item.linkState), resourceDate(item.latestPublishedAt)]);
      rows.set(signature, [...rows.get(signature) || [], index]);
    });
    return rows.values();
  };
  // Prefer actual title/source/time evidence. Only visually indistinguishable
  // records receive an ordinal, tied to ordered IDs instead of response order.
  for (const indexes of group(names)) if (indexes.length > 1) {
    const moments = indexes.map(index => items[index].latestPublishedAt ? shortDateTime(items[index].latestPublishedAt!) : "");
    if (new Set(moments).size > 1) indexes.forEach((index, i) => { if (moments[i]) names[index] += ` · ${moments[i]}`; });
  }
  for (const indexes of group(names)) if (indexes.length > 1) {
    indexes.sort((first, second) => items[first].id < items[second].id ? -1 : items[first].id > items[second].id ? 1 : 0)
      .forEach((index, rank) => { names[index] += ` · 来源条目 ${rank + 1}`; });
  }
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
        <Button variant="ghost"
          data-poster-id={item.id}
          className="resource-row"
          key={item.id}
          title={item.displayName || item.title}
          onClick={() => onOpen(item.id)}
        >
          <strong>{names[index]}</strong>
          <span className="resource-transfer">{item.transferLabel || transferLabel(item.transferType)}</span>
          <span className="resource-kind">{resourceKind(item.structuredKind)}</span>
          <span className="resource-source">{sourceSummary(item)}</span>
          <Status value={item.linkState} label={linkStateLabel(item.linkState)} />
          <time>{resourceDate(item.latestPublishedAt)}</time>
        </Button>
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

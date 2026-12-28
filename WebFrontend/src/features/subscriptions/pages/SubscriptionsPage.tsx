import { Button, PosterButton } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { PosterImage } from "../../../shared/components/PosterImage";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { Empty, FilterBar, LoadMore, Loading, PageHeader, SegmentedFilter, Status } from "../../../shared/ui";
import { useFilters, useVisiblePollInterval } from "../../../hooks";
import type { SubscriptionListItem } from "../../../types";
import { subscriptionStatusLabels } from "../../../uiLabels";
import { detailUrl, legacyDetailUrl, listUrl } from "../../../shared/lib/detailNav";
import { subscriptionPresentation, subscriptionSegment } from "../model/subscriptionParts";
import { SubscriptionInventoryNotice } from "../components/SubscriptionInventoryNotice";

import { ListReadNotice, useListReadRecovery } from "../../../shared/ui/ListReadRecovery";

const segments: Array<[value: string, label: string]> = [
  ["", "全部"], ["tracking", subscriptionStatusLabels.tracking], ["paused", subscriptionStatusLabels.paused],
  ["done", subscriptionStatusLabels.done],
];

// Only show the subscription denominator when its inventory was actually measured.
function subscriptionSummary(item: SubscriptionListItem, upcomingRelease: string | null) {
  if (upcomingRelease) return `电影 · ${upcomingRelease}`;
  const active = Number(item.activeTaskCount || 0);
  const known = item.inventoryState !== "unavailable" && item.kind === "tv" &&
    item.presentCount != null && item.expectedCount != null && item.expectedCount > 0;
  return [
    item.kind === "movie" ? "电影" : (item.season == null ? "整剧" : `第 ${item.season} 季`),
    item.archivedAt ? item.archivedAt.slice(0,10) + " 归档"
      : known ? `${item.inventoryState === "previous" ? "上次已入库" : "目标已入库"} ${item.presentCount}/${item.expectedCount}`
      : item.inventoryBlock?.reason === "identity_backfill_pending" ? "库存待核对" : active > 0 ? `${active} 个任务` : null,
  ].filter(Boolean).join(" · ");
}

// 片名、原名、别名都算。追《九门》的人可能记得的是 "Nine Gates"，也可能是当初
// 填进别名里的那个译名——三样都在同一行里，就不该只认其中一样。
function matchesKeyword(item: SubscriptionListItem, keyword: string) {
  if (!keyword) return true;
  const haystack = [item.title, item.originalTitle, item.aliases]
    .filter(Boolean).join(" ").toLowerCase();
  return haystack.includes(keyword.toLowerCase());
}

function addSubscriptionUrl(params: URLSearchParams) {
  const next = new URLSearchParams();
  const keyword = params.get("q");
  const kind = params.get("kind");
  if (keyword) next.set("q", keyword);
  if (kind) next.set("kind", kind);
  const query = next.toString();
  return `/subscriptions/add${query ? `?${query}` : ""}`;
}

/** 我的订阅只负责查看和筛选；找新内容是独立、可返回的添加流程。 */
export function SubscriptionsPage({ archived: archivedRoute = false }: { archived?: boolean } = {}) {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update, reset] = useFilters({ q: "", status: "", gaps: "" });
  const keyword = filters.q.trim();
  const discover = params.get("discover") === "1";
  const legacyId = params.get("id");
  const archived = archivedRoute || filters.status === "archived";
  const visibleInventoryPoll = useVisiblePollInterval(15000);
  const list = useQuery<SubscriptionListItem[]>({
    queryKey: ["subscriptions", archived],
    retry: false,
    refetchOnReconnect: current => current.state.status !== "error",
    queryFn: async ({ signal }) => {
      const data = await api<SubscriptionListItem[]>(
        `/api/v1/subscriptions${archived ? "?archivedOnly=true" : ""}`, { signal },
      );
      if (!Array.isArray(data) || !data.every(item => typeof item?.id === "string")) throw new Error("未能读取订阅列表");
      return data;
    },
    enabled: !discover,
    refetchInterval: query => query.state.status !== "error" && query.state.data?.some(item => ["scan_in_progress", "identity_backfill_pending"].includes(item.inventoryBlock?.reason ?? "")) ? visibleInventoryPoll : false,
  });

  const statusFilter = filters.status === "missing" ? "" : filters.status;
  const gapsOnly = filters.gaps === "1" || filters.status === "missing";
  const toggleGaps = () => setParams(current => {
    const next = new URLSearchParams(current);
    if (next.get("status") === "missing") next.delete("status");
    if (gapsOnly) next.delete("gaps"); else next.set("gaps","1");
    next.delete("cursor");
    return next;
  });
  const read = useListReadRecovery(list, ["subscriptions", archived], true,
    JSON.stringify([archived, keyword, statusFilter, gapsOnly, params.get("cursor")]));
  const items = (read.data || []).filter((item) => {
    if (!archived && item.archivedAt) return false;
    const segment = subscriptionSegment(item);
    if (statusFilter && (segment === "missing" ? "tracking" : segment) !== statusFilter) return false;
    if (!archived && gapsOnly && !(item.kind === "tv" && item.inventoryState !== "unavailable" &&
      (item.missingCount != null ? item.missingCount > 0 : ["partial","missing","not_in_library"].includes(item.status ?? "")))) return false;
    return matchesKeyword(item, keyword);
  });
  // The legacy API returns all subscription summaries. Search the full result,
  // but do not mount 1,000 off-screen poster buttons. The URL remembers the
  // opened window on return/refresh; useFilters drops the cursor on edits.
  const matchedPage = /^wall-([1-9]\d{0,5})$/.exec(params.get("cursor") || "");
  const page = matchedPage ? Number(matchedPage[1]) : 1;
  const shown = items.slice(0, 48 * page);
  const wall = usePosterListReturn(listUrl(archivedRoute ? "/subscriptions/archived" : "/subscriptions", params), shown.length, ["subscriptions",archived]);
  const more = () => setParams(current => {
    const next = new URLSearchParams(current);
    next.set("cursor", "wall-" + String(page + 1));
    return next;
  }, {replace:true, preventScrollReset:true});
  const waitingInventory = read.data?.find(item => item.inventoryState === "unavailable")
    || read.data?.find(item => item.inventoryState === "previous");

  if (legacyId) {
    const legacy = new URLSearchParams(params);
    if (archivedRoute) legacy.set("fromArchived", "1");
    return <Navigate replace to={legacyDetailUrl("/subscriptions", legacy)} />;
  }
  if (discover) return <Navigate replace to={addSubscriptionUrl(params)} />;

  return (
    <>
      <PageHeader
        title={archived ? subscriptionStatusLabels.archived : "订阅"}
        actions={archived ? [] : [{
          key: "add-subscription",
          label: "添加订阅",
          primary: true,
          onSelect: () => navigate(addSubscriptionUrl(params)),
        }]}
      />
      <FilterBar
        search={{
          trackHistory: true,
          value: filters.q,
          placeholder: archived ? "筛选归档订阅" : "筛选我的订阅",
          onChange: (value, session) => update("q", value, session),
        }}
      >
        {!archived && <Button variant="outline" type="button" aria-pressed={gapsOnly} onClick={toggleGaps}>只看缺集</Button>}
        {!archived && <SegmentedFilter
          label="订阅状态"
          value={statusFilter}
          options={segments}
          onChange={value => {
            if (filters.status !== "missing") { update("status", value); return; }
            setParams(current => {
              const next = new URLSearchParams(current);
              next.set("gaps","1"); next.delete("cursor");
              if (value) next.set("status",value); else next.delete("status");
              return next;
            });
          }}
        />}
      </FilterBar>
      {!archived && !read.stale && waitingInventory && <SubscriptionInventoryNotice block={waitingInventory.inventoryBlock} previous={waitingInventory.inventoryState === "previous"} />}
      <ListReadNotice read={read} />
      {read.loading ? <Loading /> : !read.data ? null : (
        <>
          {items.length ? (
            <><section className="poster-grid" aria-label="订阅列表" ref={wall.grid}>
              {shown.map((item) => {
                const { badge, upcomingRelease } = subscriptionPresentation(item);
                return (
                  <PosterButton
                    key={item.id}
                    type="button"
                    disabled={read.stale}
                    data-poster-id={item.id}
                    onClick={() => {
                      const base = detailUrl("/subscriptions", item.id, params);
                      wall.open(item.id, archivedRoute ? `${base}${base.includes("?") ? "&" : "?"}fromArchived=1` : base);
                    }}
                  >
                    <div className="poster">
                      <PosterImage src={item.posterURL} title={item.title} variant="card" />
                      <div className="poster-badges">
                        {!archived && badge && badge.value !== "running" && <Status {...badge} />}
                      </div>
                    </div>
                    <strong>{item.title}</strong>
                    <span>{subscriptionSummary(item, upcomingRelease)}</span>
                  </PosterButton>
                );
              })}
            </section>
            {items.length > 48 && <LoadMore loaded={shown.length} total={items.length} onMore={shown.length<items.length ? more : undefined}/>}
            </>
          ) : (
            <Empty action={(keyword || (!archived && (filters.status || gapsOnly))) &&
              <Button variant="outline" type="button" onClick={archived ? () => update("q", "") : reset}>清除筛选</Button>}>
              {keyword ? "没有匹配的订阅" : archived ? "暂无归档订阅" : (filters.status || gapsOnly) ? "此分类暂无订阅" : "暂无订阅"}
            </Empty>
          )}
        </>
      )}
    </>
  );
}

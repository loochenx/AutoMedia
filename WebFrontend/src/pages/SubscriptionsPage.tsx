import { useQuery } from "@tanstack/react-query";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { usePosterListReturn } from "../components/posterReturn";
import { Empty, ErrorState, FilterBar, LoadMore, Loading, PageHeader, SegmentedFilter, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { SubscriptionListItem } from "../types";
import { subscriptionStatusLabels } from "../uiLabels";
import { detailUrl, legacyDetailUrl, listUrl } from "./detailNav";
import { subscriptionPresentation, subscriptionSegment } from "./subscriptionParts";
import { SubscriptionSections } from "./subscription/SubscriptionSections";
import { SubscriptionInventoryNotice } from "./subscription/SubscriptionInventoryNotice";

const segments: Array<[value: string, label: string]> = [
  ["", "全部"], ["tracking", subscriptionStatusLabels.tracking], ["missing", subscriptionStatusLabels.missing],
  ["done", subscriptionStatusLabels.done],
];

/**
 * 卡片只有 145px 宽，摆不下「第 1 季 · 7 个任务进行中」。季和在跑的任务数是这里
 * 唯一还需要的两件事，任务在跑本身就是重点，进行中三个字留给详情页。
 */
function subscriptionSummary(item: SubscriptionListItem, upcomingRelease: string | null) {
  if (upcomingRelease) return `电影 · ${upcomingRelease}`;
  const active = Number(item.activeTaskCount || 0);
  return [
    item.kind === "movie" ? "电影" : (item.season == null ? "整剧" : `第 ${item.season} 季`),
    active > 0 ? `${active} 个任务` : null,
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
export function SubscriptionsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update, reset] = useFilters({ q: "", status: "" });
  const keyword = filters.q.trim();
  const discover = params.get("discover") === "1";
  const legacyId = params.get("id");
  const archived = filters.status === "archived";
  const list = useQuery({
    queryKey: ["subscriptions", archived],
    queryFn: () =>
      api<SubscriptionListItem[]>(
        `/api/v1/subscriptions${archived ? "?archivedOnly=true" : ""}`,
      ),
    enabled: !discover,
  });

  const items = (list.data || []).filter((item) => {
    if (!archived && item.archivedAt) return false;
    if (filters.status && subscriptionSegment(item) !== filters.status) return false;
    return matchesKeyword(item, keyword);
  });
  // The legacy API returns all subscription summaries. Search the full result,
  // but do not mount 1,000 off-screen poster buttons. The URL remembers the
  // opened window on return/refresh; useFilters drops the cursor on edits.
  const matchedPage = /^wall-([1-9]\d{0,5})$/.exec(params.get("cursor") || "");
  const page = matchedPage ? Number(matchedPage[1]) : 1;
  const shown = items.slice(0, 48 * page);
  const wall = usePosterListReturn(listUrl("/subscriptions", params), shown.length, ["subscriptions",archived]);
  const more = () => setParams(current => {
    const next = new URLSearchParams(current);
    next.set("cursor", "wall-" + String(page + 1));
    return next;
  }, {replace:true, preventScrollReset:true});
  const waitingInventory = list.data?.find(item => item.inventoryState === "unavailable");

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/subscriptions", params)} />;
  if (discover) return <Navigate replace to={addSubscriptionUrl(params)} />;

  return (
    <>
      <SubscriptionSections active={archived ? "archived" : "list"} />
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
          value: filters.q,
          placeholder: archived ? "筛选归档订阅" : "筛选我的订阅",
          onChange: (value) => update("q", value),
        }}
      >
        {!archived && <SegmentedFilter
          label="订阅状态"
          value={filters.status}
          options={segments}
          onChange={(value) => update("status", value)}
        />}
      </FilterBar>
      {!archived && waitingInventory && <SubscriptionInventoryNotice block={waitingInventory.inventoryBlock} />}
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : (
        <>
          {items.length ? (
            <><section className="poster-grid" aria-label="订阅列表" ref={wall.grid}>
              {shown.map((item) => {
                const { badge, upcomingRelease } = subscriptionPresentation(item);
                return (
                  <button
                    className="poster-card"
                    key={item.id}
                    type="button"
                    data-poster-id={item.id}
                    onClick={() => wall.open(item.id, detailUrl("/subscriptions", item.id, params))}
                  >
                    <div className="poster">
                      <PosterImage src={item.posterURL} title={item.title} variant="card" />
                      <div className="poster-badges">
                        {badge && badge.value !== "running" && <Status {...badge} />}
                      </div>
                    </div>
                    <strong>{item.title}</strong>
                    <span>{subscriptionSummary(item, upcomingRelease)}</span>
                  </button>
                );
              })}
            </section>
            {items.length > 48 && <LoadMore loaded={shown.length} total={items.length} onMore={shown.length<items.length ? more : undefined}/>}
            </>
          ) : (
            <Empty action={(keyword || (!archived && filters.status)) &&
              <button type="button" onClick={archived ? () => update("q", "") : reset}>清除筛选</button>}>
              {keyword ? "没有匹配的订阅" : archived ? "暂无归档订阅" : filters.status ? "此分类暂无订阅" : "暂无订阅"}
            </Empty>
          )}
        </>
      )}
    </>
  );
}

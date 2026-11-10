import { useQuery } from "@tanstack/react-query";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { usePosterListReturn } from "../components/posterReturn";
import { Empty, ErrorState, FilterBar, Loading, PageHeader, SegmentedFilter, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { SubscriptionListItem } from "../types";
import { detailUrl, legacyDetailUrl, listUrl } from "./detailNav";
import { subscriptionDone } from "./libraryParts";

// 只列真会挂出来的那几个。完结、当前完整、追更中、已入库都不走这张表——
// 前两个由「订阅完成」承接，后两个不挂角标。
const subscriptionStatusLabels: Record<string, string> = {
  partial: "缺集",
  missing: "存在缺集",
  not_in_library: "未入库",
  queued: "等待核对",
};

// 追平了的订阅不用喊。七张卡片都挂一句「追更中」，真正缺集的那张就沉进去了
// ——所以还在跑的理想态不挂角标，剩下的才挂。
const quietStatuses = new Set(["current_complete", "in_library"]);

// 一条订阅只落在一档里。「缺集的也算追更中、追更中的也算全部」这种分法筛完还是
// 原来那一屏，等于没筛，所以按「要不要动手」排出优先级，各归各档。
const segments: Array<[value: string, label: string]> = [
  ["", "全部"], ["missing", "缺集"], ["tracking", "追更中"], ["done", "已完成"], ["archived", "已归档"],
];

const missingStatuses = new Set(["partial", "missing", "not_in_library"]);

export function subscriptionSegment(item: SubscriptionListItem): string {
  if (item.archivedAt) return "archived";
  if (missingStatuses.has(item.status || "")) return "missing";
  if (subscriptionDone(item)) return "done";
  return "tracking";
}

function subscriptionBadges(item: SubscriptionListItem): Array<{ value: string; label: string }> {
  if (item.archivedAt) return [{ value: "cancelled", label: "已归档" }];
  const status = item.status || "queued";
  // 完结收齐和电影入库不是「暂时追平」，是这条订阅到此为止了。它跟「追更中」
  // 是两种未来，卡片上看不出区别的话，就没法知道哪几条还会自己动。
  if (subscriptionDone(item)) {
    return [{ value: "subscribed_done", label: "订阅完成" }];
  }
  if (quietStatuses.has(status)) return [];
  return [{ value: status, label: subscriptionStatusLabels[status] || "状态未知" }];
}

/**
 * 卡片只有 145px 宽，摆不下「第 1 季 · 7 个任务进行中」。季和在跑的任务数是这里
 * 唯一还需要的两件事，任务在跑本身就是重点，进行中三个字留给详情页。
 */
function subscriptionSummary(item: SubscriptionListItem) {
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
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update] = useFilters({ q: "", status: "" });
  const keyword = filters.q.trim();
  const discover = params.get("discover") === "1";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and the task tracker's older links.
  const legacyId = params.get("id");
  const archived = filters.status === "archived";
  const list = useQuery({
    queryKey: ["subscriptions", archived],
    queryFn: () =>
      api<SubscriptionListItem[]>(
        `/api/v1/subscriptions${archived ? "?includeArchived=true" : ""}`,
      ),
    enabled: !discover,
  });

  const items = (list.data || []).filter((item) => {
    if (!archived && item.archivedAt) return false;
    if (filters.status && subscriptionSegment(item) !== filters.status) return false;
    return matchesKeyword(item, keyword);
  });
  const wall = usePosterListReturn(listUrl("/subscriptions", params), items.length);

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/subscriptions", params)} />;
  if (discover) return <Navigate replace to={addSubscriptionUrl(params)} />;

  return (
    <>
      <PageHeader
        title="订阅"
        actions={[{
          key: "add-subscription",
          label: "添加订阅",
          primary: true,
          onSelect: () => navigate(addSubscriptionUrl(params)),
        }]}
      />
      <FilterBar
        search={{
          value: filters.q,
          placeholder: "筛选我的订阅",
          onChange: (value) => update("q", value),
        }}
      >
        <SegmentedFilter
          label="订阅状态"
          value={filters.status}
          options={segments}
          onChange={(value) => update("status", value)}
        />
      </FilterBar>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : (
        <>
          {items.length ? (
            <section className="poster-grid" aria-label="订阅列表" ref={wall.grid}>
              {items.map((item) => (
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
                      {subscriptionBadges(item).map((badge) => (
                        <Status key={badge.value} value={badge.value} label={badge.label} />
                      ))}
                    </div>
                  </div>
                  <strong>{item.title}</strong>
                  <span>{subscriptionSummary(item)}</span>
                </button>
              ))}
            </section>
          ) : keyword ? (
            <Empty hint="这里只查找已经订阅的内容。需要添加新内容，请使用页头的“添加订阅”。">没有匹配的订阅</Empty>
          ) : (
            <Empty hint="订阅之后会自动检索资源、转存到 115 并生成 STRM。">
              {filters.status ? "这一档里暂时没有订阅" : "暂无订阅"}
            </Empty>
          )}
        </>
      )}
    </>
  );
}

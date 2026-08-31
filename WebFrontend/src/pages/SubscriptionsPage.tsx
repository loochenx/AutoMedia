import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, ImeInput, Loading, PageHeader, SegmentedFilter, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { SubscriptionListItem } from "../types";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { subscriptionDone } from "./libraryParts";
import { MediaSearch } from "./MediaSearch";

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
    item.kind === "movie" ? "电影" : `第 ${item.season || 1} 季`,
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

/**
 * 找一部新剧和看自己追了什么是同一件事的两端，但它们不是同一个动作。这页默认
 * 只管后者：输入框过滤我已经订的，一个字都不会把整页换掉；确实没有的时候，结果
 * 区下面那条「去 TMDB 找」才把页面切进发现模式（地址里多一个 discover）。
 *
 * 筛选与关键词都走地址，前进后退能回到当时那一屏；发现模式下的媒体类型同理。
 */
export function SubscriptionsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update] = useFilters({ q: "", status: "", kind: "tv" });
  const keyword = filters.q.trim();
  const discover = params.get("discover") === "1";
  const mediaType = filters.kind === "movie" ? "movie" : "tv";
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

  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/subscriptions", params)} />;

  const items = (list.data || []).filter((item) => {
    if (!archived && item.archivedAt) return false;
    if (filters.status && subscriptionSegment(item) !== filters.status) return false;
    return matchesKeyword(item, keyword);
  });

  return (
    <>
      <PageHeader
        title="订阅"
        actions={discover ? [{
          key: "back-to-mine",
          label: "返回我的订阅",
          onSelect: () => updateParams((next) => next.delete("discover")),
        }] : []}
      />
      <div className="filter-bar subscription-filters">
        <label className="filter-search">
          <Search size={16} />
          <ImeInput
            value={filters.q}
            onChange={(event) => update("q", event.target.value)}
            placeholder={discover ? "搜索 TMDB，添加新的订阅" : "筛选我的订阅"}
          />
        </label>
        {discover ? (
          <select
            aria-label="媒体类型"
            value={mediaType}
            onChange={(event) => update("kind", event.target.value)}
          >
            <option value="tv">剧集</option>
            <option value="movie">电影</option>
          </select>
        ) : (
          <SegmentedFilter
            label="订阅状态"
            value={filters.status}
            options={segments}
            onChange={(value) => update("status", value)}
          />
        )}
      </div>
      {discover ? <MediaSearch query={keyword} mediaType={mediaType} /> : list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : (
        <>
          {items.length ? (
            <section className="poster-grid">
              {items.map((item) => (
                <button
                  className="poster-card"
                  key={item.id}
                  onClick={() => navigate(detailUrl("/subscriptions", item.id, params))}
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
            <Empty hint="这里只找我已经订阅的。想追新的，用下面那条去 TMDB 搜。">没有匹配的订阅</Empty>
          ) : (
            <Empty hint="订阅之后会自动检索资源、转存到 115 并生成 STRM。">
              {filters.status ? "这一档里暂时没有订阅" : "暂无订阅"}
            </Empty>
          )}
          {/* 切换到 TMDB 是一次明确的动作，不是打字的副作用——上一版一敲字整页就
              换成了搜索结果，自己订的那些当场消失。 */}
          <p className="discover-hint">
            {keyword ? `在我的订阅里没找到「${keyword}」？` : "想追一部还没订的？"}
            <button type="button" onClick={() => updateParams((next) => next.set("discover", "1"))}>
              去 TMDB 搜索{keyword ? `「${keyword}」` : ""}
            </button>
          </p>
        </>
      )}
    </>
  );
}

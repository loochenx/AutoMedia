import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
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

function subscriptionBadges(item: any): Array<{ value: string; label: string }> {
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
function subscriptionSummary(item: any) {
  const active = Number(item.activeTaskCount || 0);
  return [
    item.kind === "movie" ? "电影" : `第 ${item.season || 1} 季`,
    active > 0 ? `${active} 个任务` : null,
  ].filter(Boolean).join(" · ");
}

/**
 * 找一部新剧和看自己追了什么是同一件事的两端，所以它们是同一页的两个状态：
 * 地址里没有 "q" 就是我的订阅，有就是 TMDB 结果。搜索词走地址而不是组件状态，
 * 前进后退才能回到当时那一屏。两个状态都是海报墙，点一张卡片都是进详情——
 * 换的是内容，不是操作方式。
 */
export function SubscriptionsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const archived = params.get("archived") === "true";
  const query = (params.get("q") || "").trim();
  const mediaType = params.get("kind") === "movie" ? "movie" : "tv";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and the task tracker's older links.
  const legacyId = params.get("id");
  const [input, setInput] = useState(query);
  useEffect(() => setInput(query), [query]);
  const list = useQuery({
    queryKey: ["subscriptions", archived],
    queryFn: () =>
      api<any[]>(
        `/api/v1/subscriptions${archived ? "?includeArchived=true" : ""}`,
      ),
    enabled: !query,
  });

  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const keyword = input.trim();
    updateParams((next) => {
      if (keyword) next.set("q", keyword);
      else next.delete("q");
      next.set("kind", mediaType);
    });
  };

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/subscriptions", params)} />;
  const items = archived
    ? list.data || []
    : (list.data || []).filter((item) => !item.archivedAt);
  return (
    <>
      <PageHeader
        title="订阅"
        actions={query ? [{
          key: "back-to-mine",
          label: "返回我的订阅",
          onSelect: () => updateParams((next) => { next.delete("q"); next.delete("kind"); }),
        }] : []}
        extra={query ? undefined : (
          <label className="toggle">
            <input
              type="checkbox"
              checked={archived}
              onChange={(event) => {
                const checked = event.target.checked;
                updateParams((next) => checked ? next.set("archived", "true") : next.delete("archived"));
              }}
            />
            显示已归档
          </label>
        )}
      />
      <form className="search-bar" onSubmit={submit}>
        <Search size={18} />
        <input
          value={input}
          onChange={(event) => setInput(event.target.value)}
          placeholder="搜索片名，添加新的订阅"
        />
        <select
          aria-label="媒体类型"
          value={mediaType}
          onChange={(event) => updateParams((next) => next.set("kind", event.target.value))}
        >
          <option value="tv">剧集</option>
          <option value="movie">电影</option>
        </select>
        <button className="primary">搜索</button>
      </form>
      {query ? <MediaSearch query={query} mediaType={mediaType} /> : list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : (
        <>
          {!items.length && <Empty hint="用上面的搜索框找到想追的剧，订阅之后会自动检索资源、转存到 115 并生成 STRM。">暂无订阅</Empty>}
          <section className="poster-grid">
            {items.map((item: any) => (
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
        </>
      )}
    </>
  );
}

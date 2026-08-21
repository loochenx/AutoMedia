import { useQuery } from "@tanstack/react-query";
import { MoreHorizontal, Search } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { MediaSearch } from "./MediaSearch";

const subscriptionStatusLabels: Record<string, string> = {
  complete: "当前完整",
  current_complete: "当前完整",
  partial: "部分入库",
  missing: "存在缺集",
  importing: "入库中",
  in_library: "已入库",
  queued: "等待核对",
};

/**
 * 找一部新剧和看自己追了什么是同一件事的两端，所以它们是同一页的两个状态：
 * 地址里没有 "q" 就是我的订阅，有就是 TMDB 结果。搜索词走地址而不是组件状态，
 * 前进后退才能回到当时那一屏。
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
        actions={query ? (
          <button onClick={() => updateParams((next) => { next.delete("q"); next.delete("kind"); })}>
            返回我的订阅
          </button>
        ) : (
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
          <section className="media-list">
            {items.map((item: any) => (
              <article className="media-row" key={item.id}>
                <div className="media-thumb">
                  <PosterImage src={item.posterURL} title={item.title} />
                </div>
                <div className="media-main">
                  <div>
                    <strong>{item.title}</strong>
                    <p>
                      {item.kind === "movie"
                        ? "电影"
                        : `第 ${item.season || 1} 季`}{" "}
                      · {item.activeTaskCount || 0} 个任务进行中
                    </p>
                  </div>
                  <Status
                    value={item.archivedAt ? "cancelled" : item.status || "queued"}
                    label={item.archivedAt ? "已归档" : subscriptionStatusLabels[item.status] || "状态未知"}
                  />
                  <button
                    className="primary subtle"
                    onClick={() => navigate(detailUrl("/subscriptions", item.id, params))}
                  >
                    查看详情
                  </button>
                  <button
                    className="icon-button"
                    aria-label="更多操作"
                    onClick={() => navigate(detailUrl("/subscriptions", item.id, params))}
                  >
                    <MoreHorizontal size={18} />
                  </button>
                </div>
              </article>
            ))}
          </section>
        </>
      )}
    </>
  );
}

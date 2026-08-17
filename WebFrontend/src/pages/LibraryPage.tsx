import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, ImeInput, Loading, PageHeader, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { CursorPage } from "../types";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { episodeProgress, mediaStatus } from "./libraryParts";

export function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update] = useFilters({
    query: "",
    kind: "",
    libraryId: "",
    status: "",
  });
  const cursor = params.get("cursor") || "";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and older links.
  const legacyId = params.get("id");
  const search = new URLSearchParams({ ...filters, limit: "50" });
  if (cursor) search.set("cursor", cursor);
  const list = useQuery({
    queryKey: ["library", search.toString()],
    queryFn: () =>
      api<CursorPage<any>>(`/api/v1/library?${search.toString()}`),
  });
  const libraries = useQuery({
    queryKey: ["library-options"],
    queryFn: () => api<any[]>("/api/v1/library/options"),
  });
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/library", params)} />;

  return (
    <>
      <PageHeader
        title="媒体库"
      />
      <div className="filter-bar">
        <label className="filter-search">
          <Search size={16} />
          <ImeInput
            value={filters.query}
            onChange={(event) => update("query", event.target.value)}
            placeholder="搜索标题"
          />
        </label>
        <select value={filters.kind} onChange={(event) => update("kind", event.target.value)}>
          <option value="">全部类型</option><option value="movie">电影</option><option value="tv">剧集</option>
        </select>
        <select value={filters.libraryId} onChange={(event) => update("libraryId", event.target.value)}>
          <option value="">全部 Emby 媒体库</option>
          {(libraries.data || []).map((library) => (
            <option key={library.libraryId} value={library.libraryId}>
              {library.libraryName}（{library.itemCount}）
            </option>
          ))}
        </select>
        <select value={filters.status} onChange={(event) => update("status", event.target.value)}>
          <option value="">全部完整度</option><option value="complete">当前完整</option><option value="partial">部分入库</option><option value="missing">存在缺集</option>
        </select>
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>暂无媒体</Empty> : (
        <section className="media-list">
          {list.data.items.map((item: any) => (
            <button className="media-row clickable" key={item.id} onClick={() => navigate(detailUrl("/library", item.id, params))}>
              <div className="media-thumb"><PosterImage src={item.posterURL} title={item.title} /></div>
              <div className="media-main">
                <div><strong>{item.title}</strong><p>{item.libraryName || "Emby"} · {item.productionYear || "年份未知"}</p></div>
                <Status value={item.status || "complete"} label={mediaStatus(item)} />
                <span className="episode-progress">{item.kind === "tv" ? episodeProgress(item) : "电影"}</span>
              </div>
            </button>
          ))}
        </section>
      )}
      <div className="pagination">
        {list.data?.nextCursor && <button onClick={() => updateParams((next) => next.set("cursor", list.data!.nextCursor!))}>下一页</button>}
      </div>
    </>
  );
}

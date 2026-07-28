import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Drawer } from "../components/Drawer";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { CursorPage } from "../types";

export function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const [filters, update] = useFilters({
    query: "",
    kind: "",
    libraryId: "",
    status: "",
  });
  const cursor = params.get("cursor") || "";
  const selectedId = params.get("id");
  const search = new URLSearchParams({ ...filters, limit: "50" });
  if (cursor) search.set("cursor", cursor);
  const list = useQuery({
    queryKey: ["library", search.toString()],
    queryFn: () =>
      api<CursorPage<any>>(`/api/v1/library?${search.toString()}`),
  });
  const detail = useQuery({
    queryKey: ["library-item", selectedId],
    queryFn: () => api<any>(`/api/v1/library/${selectedId}`),
    enabled: Boolean(selectedId),
  });
  return (
    <>
      <PageHeader
        eyebrow="EMBY SNAPSHOT"
        title="媒体库"
        description="只展示本地缓存的 Emby 快照，不因浏览页面请求 Emby。"
      />
      <div className="filter-bar">
        <label className="filter-search">
          <Search size={16} />
          <input
            value={filters.query}
            onChange={(event) => update("query", event.target.value)}
            placeholder="搜索标题"
          />
        </label>
        <select value={filters.kind} onChange={(event) => update("kind", event.target.value)}>
          <option value="">全部类型</option><option value="movie">电影</option><option value="tv">剧集</option>
        </select>
        <select value={filters.status} onChange={(event) => update("status", event.target.value)}>
          <option value="">全部完整度</option><option value="complete">当前完整</option><option value="partial">部分入库</option><option value="missing">存在缺集</option>
        </select>
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>媒体库快照为空</Empty> : (
        <section className="media-list">
          {list.data.items.map((item: any) => (
            <button className="media-row clickable" key={item.id} onClick={() => {
              params.set("id", item.id); setParams(params);
            }}>
              <div className="media-thumb">{item.posterURL ? <img src={item.posterURL} alt="" /> : "MV"}</div>
              <div className="media-main">
                <div><strong>{item.title}</strong><p>{item.libraryName || "Emby"} · {item.productionYear || "年份未知"}</p></div>
                <Status value={item.status || "complete"} label={item.status || "已入库"} />
                <span>{item.presentEpisodeCount || 0}/{item.expectedEpisodeCount || 0} 集</span>
              </div>
            </button>
          ))}
        </section>
      )}
      <div className="pagination">
        {list.data?.nextCursor && <button onClick={() => { params.set("cursor", list.data!.nextCursor!); setParams(params); }}>下一页</button>}
      </div>
      {selectedId && (
        <Drawer title={detail.data?.title || "媒体详情"} onClose={() => { params.delete("id"); setParams(params); }}>
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : (
            <div className="detail-stack">
              <p>{detail.data?.overview || "暂无简介"}</p>
              <dl className="detail-grid">
                <dt>媒体库</dt><dd>{detail.data?.libraryName || "—"}</dd>
                <dt>年份</dt><dd>{detail.data?.productionYear || "—"}</dd>
                <dt>时长</dt><dd>{detail.data?.runtimeMinutes ? `${detail.data.runtimeMinutes} 分钟` : "—"}</dd>
                <dt>完整度</dt><dd>{detail.data?.status || "已入库"}</dd>
              </dl>
              <h3>每集状态</h3>
              <div className="episode-grid">
                {(detail.data?.episodes || []).map((episode: any) => (
                  <div className="episode" key={`${episode.season}-${episode.episode}`}>
                    <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
                    <span>{episode.title || "未命名"}</span>
                    <Status value={episode.status} label={episode.status} />
                  </div>
                ))}
              </div>
            </div>
          )}
        </Drawer>
      )}
    </>
  );
}

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { PosterImage } from "../components/PosterImage";
import { ActionNotice, Empty, ErrorState, ImeInput, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback, useFilters } from "../hooks";
import type { CursorPage } from "../types";
import { episodeStatusLabel } from "../uiLabels";

const statusLabels: Record<string, string> = {
  complete: "电影已入库",
  current_complete: "当前完整",
  partial: "部分入库",
  missing: "存在缺集",
  importing: "入库中",
  in_library: "已入库（未追更）",
};

function episodeProgress(item: any) {
  const present = Number(item.presentEpisodeCount || 0);
  const expected = Number(item.expectedEpisodeCount || 0);
  if (item.expectedEpisodeCountKnown && expected > 0) {
    return `${present}/${expected} 集`;
  }
  const season = Number(item.latestEpisodeSeason || 0);
  const episode = Number(item.latestEpisodeNumber || 0);
  if (season > 0 && episode > 0) {
    return `已入库 ${present} 集 · 更新至第 ${season} 季第 ${episode} 集`;
  }
  return `已入库 ${present} 集`;
}

function mediaStatus(item: any) {
  if (item.kind === "tv" && item.subscriptionTracked && item.status === "in_library") {
    return "已追更";
  }
  return statusLabels[item.status] || (item.status ? episodeStatusLabel(item.status) : "已入库");
}

export function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const client = useQueryClient();
  const action = useActionFeedback();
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
  return (
    <>
      <PageHeader
        title="媒体库"
      />
      <ActionNotice feedback={action.feedback} />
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
            <button className="media-row clickable" key={item.id} onClick={() => {
              updateParams((next) => next.set("id", item.id));
            }}>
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
      {selectedId && (
        <Drawer title={detail.data?.title || "媒体详情"} onClose={() => updateParams((next) => next.delete("id"))}>
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : (
            <div className="detail-stack">
              <p>{detail.data?.overview || "暂无简介"}</p>
              <dl className="detail-grid">
                <dt>媒体库</dt><dd>{detail.data?.libraryName || "—"}</dd>
                <dt>年份</dt><dd>{detail.data?.productionYear || "—"}</dd>
                <dt>时长</dt><dd>{detail.data?.runtimeMinutes ? `${detail.data.runtimeMinutes} 分钟` : "—"}</dd>
                <dt>完整度</dt><dd>{mediaStatus(detail.data || {})}</dd>
                {detail.data?.kind === "tv" && <><dt>进度</dt><dd>{episodeProgress(detail.data)}</dd></>}
                {detail.data?.kind === "tv" && <><dt>追更</dt><dd>{detail.data.subscriptionTracked ? "已订阅" : "未订阅"}</dd></>}
              </dl>
              {detail.data?.kind === "tv" && !detail.data?.subscriptionTracked && detail.data?.tmdbId && (
                <button
                  className="primary"
                  disabled={action.busy}
                  onClick={() => void action.run(async () => {
                    const result = await post(`/api/v1/library/${selectedId}/subscribe`);
                    await client.invalidateQueries({ queryKey: ["library"] });
                    await detail.refetch();
                    return result;
                  }, "追更已开始")}
                >
                  追更订阅
                </button>
              )}
              <h3>每集状态</h3>
              <div className="episode-grid">
                {(detail.data?.episodes || []).map((episode: any) => (
                  <div className="episode" key={`${episode.season}-${episode.episode}`}>
                    <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
                    <span>{episode.title || "未命名"}</span>
                    <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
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

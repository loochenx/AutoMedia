import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { type FormEvent, useState } from "react";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { ActionNotice, Empty, ErrorState, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";

export function DiscoverPage() {
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [mediaType, setMediaType] = useState<"tv" | "movie">("tv");
  const [selected, setSelected] = useState<any>(null);
  const action = useActionFeedback();
  const search = useQuery({
    queryKey: ["discover", mediaType, query],
    queryFn: () =>
      api<any[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(query)}&mediaType=${mediaType}`,
      ),
    enabled: Boolean(query),
  });
  const detail = useQuery({
    queryKey: ["discover-detail", selected?.mediaType || mediaType, selected?.tmdbId || selected?.id],
    queryFn: () => api<any>(
      `/api/v1/discovery/${selected.mediaType || mediaType}/${selected.tmdbId || selected.id}`,
    ),
    enabled: Boolean(selected?.tmdbId || selected?.id),
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setQuery(input.trim());
  };
  return (
    <>
      <PageHeader
        eyebrow="DISCOVERY"
        title="媒体发现"
        description="通过 TMDB 发现媒体并创建订阅；资源匹配在任务中心完成。"
      />
      <form className="search-bar" onSubmit={submit}>
        <Search size={18} />
        <input
          value={input}
          onChange={(event) => setInput(event.target.value)}
          placeholder="搜索电影、剧集、动漫或综艺"
        />
        <select
          aria-label="媒体类型"
          value={mediaType}
          onChange={(event) => setMediaType(event.target.value as "tv" | "movie")}
        >
          <option value="tv">剧集</option>
          <option value="movie">电影</option>
        </select>
        <button className="primary">搜索</button>
      </form>
      <ActionNotice feedback={action.feedback} />
      {search.error && <ErrorState error={search.error} />}
      {!query && <Empty>输入标题开始发现媒体</Empty>}
      {query && !search.isLoading && search.data?.length === 0 && (
        <Empty>没有找到相关媒体</Empty>
      )}
      <section className="poster-grid">
        {(search.data || []).map((item: any) => (
          <button
            className="poster-card"
            key={`${item.mediaType || item.kind}-${item.id || item.tmdbId}`}
            onClick={() => setSelected(item)}
          >
            <div className="poster">
              {item.posterURL || item.posterUrl ? (
                <img
                  src={item.posterURL || item.posterUrl}
                  alt=""
                  referrerPolicy="no-referrer"
                />
              ) : (
                <span>暂无海报</span>
              )}
              {(item.subscribed || item.subscriptionTracked) && (
                <Status value="ok" label="已订阅" />
              )}
            </div>
            <strong>{item.title || item.name}</strong>
            <span>{item.year || item.releaseDate || "年份未知"}</span>
          </button>
        ))}
      </section>
      {selected && (
        <Drawer title={selected.title || selected.name} onClose={() => setSelected(null)}>
          <div className="detail-stack">
            {detail.error && <ErrorState error={detail.error} />}
            <p>{detail.data?.overview || selected.overview || "暂无简介"}</p>
            <dl className="detail-grid">
              <dt>TMDB ID</dt><dd>{detail.data?.tmdbId || selected.tmdbId || selected.id}</dd>
              <dt>类型</dt><dd>{detail.data?.mediaType || selected.mediaType || selected.kind}</dd>
              <dt>媒体库</dt><dd>{(detail.data?.inLibrary ?? selected.inLibrary) ? "已入库" : "未入库"}</dd>
            </dl>
            {!(detail.data?.subscribed ?? detail.data?.subscriptionTracked ?? selected.subscribed ?? selected.subscriptionTracked) && (
              <button
                className="primary"
                disabled={action.busy}
                onClick={() => void action.run(async () => {
                  const media = detail.data || selected;
                  const result = await post("/api/v1/subscriptions", {
                    title: media.title || media.name,
                    originalTitle: media.originalTitle,
                    tmdbId: media.tmdbId || media.id,
                    kind: (media.mediaType || media.kind) === "movie" ? "movie" : "tv",
                    season: media.season || 1,
                    posterPath: media.posterPath,
                    releaseDate: media.releaseDate,
                    firstAirDate: media.firstAirDate,
                  });
                  await search.refetch();
                  setSelected(null);
                  return result;
                }, "已创建订阅并开始本地核对")}
              >
                创建订阅
              </button>
            )}
          </div>
        </Drawer>
      )}
    </>
  );
}

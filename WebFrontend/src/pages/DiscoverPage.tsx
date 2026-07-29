import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { type FormEvent, useState } from "react";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { Empty, ErrorState, PageHeader, Status } from "../components/UI";

export function DiscoverPage() {
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<any>(null);
  const search = useQuery({
    queryKey: ["discover", query],
    queryFn: () =>
      api<any[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(query)}`,
      ),
    enabled: Boolean(query),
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
        <button className="primary">搜索</button>
      </form>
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
              {item.subscriptionTracked && (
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
            <p>{selected.overview || "暂无简介"}</p>
            <dl className="detail-grid">
              <dt>TMDB ID</dt><dd>{selected.tmdbId || selected.id}</dd>
              <dt>类型</dt><dd>{selected.mediaType || selected.kind}</dd>
              <dt>媒体库</dt><dd>{selected.inLibrary ? "已入库" : "未入库"}</dd>
            </dl>
            {!selected.subscriptionTracked && (
              <button
                className="primary"
                onClick={() =>
                  void post("/api/v1/subscriptions", {
                    title: selected.title || selected.name,
                    originalTitle: selected.originalTitle,
                    tmdbId: selected.tmdbId || selected.id,
                    kind:
                      selected.mediaType === "movie" ||
                      selected.kind === "movie"
                        ? "movie"
                        : "tv",
                    season: selected.season || 1,
                    posterPath: selected.posterPath,
                    releaseDate: selected.releaseDate,
                    firstAirDate: selected.firstAirDate,
                  }).then(() => setSelected(null))
                }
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

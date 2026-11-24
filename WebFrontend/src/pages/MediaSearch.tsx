import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, Loading, Status } from "../components/UI";
import { detailUrl, tmdbDetailUrl } from "./detailNav";

/**
 * 搜索结果一条，见 app/routes/product.py 的 discovery_search()。
 * 末尾几个字段后端从不返回，是历史遗留的兜底读取，保留但标为可选。
 */
type TmdbSearchResult = {
  id: number;
  mediaType: string;
  title: string;
  originalTitle?: string | null;
  year?: number | null;
  posterPath?: string | null;
  posterURL?: string | null;
  releaseDate?: string | null;
  firstAirDate?: string | null;
  subscribed: boolean;
  subscriptionId?: string | null;
  inLibrary: boolean;
  kind?: string;
  tmdbId?: number;
  name?: string;
  posterUrl?: string;
  subscriptionTracked?: boolean;
};

/**
 * TMDB 搜索结果。搜索框和媒体类型归新增页管，这里负责防抖请求和结果跳转。已经
 * 订阅过的直接进现有订阅，剩下的进 TMDB 详情，在那里确认季与起始集。
 */
export function MediaSearch({
  query,
  mediaType,
}: {
  query: string;
  mediaType: "tv" | "movie";
}) {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [debouncedQuery, setDebouncedQuery] = useState("");

  useEffect(() => {
    if (!query) {
      setDebouncedQuery("");
      return;
    }
    const timer = window.setTimeout(() => setDebouncedQuery(query), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  const search = useQuery({
    queryKey: ["discover", mediaType, debouncedQuery],
    queryFn: () =>
      api<TmdbSearchResult[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(debouncedQuery)}&mediaType=${mediaType}`,
      ),
    enabled: Boolean(debouncedQuery),
  });
  if (!query) {
    return <Empty hint="输入片名或原名，搜索 TMDB 后添加订阅。">搜索想订阅的内容</Empty>;
  }
  if (query !== debouncedQuery) return <Loading />;
  if (search.isLoading) return <Loading />;
  if (search.error) return <>
    <ErrorState error={search.error} />
    <button type="button" disabled={search.isFetching} onClick={() => void search.refetch()}>重试</button>
  </>;
  if (!search.data?.length) {
    return <Empty hint="换个关键词，或者用原名再搜一次。">暂无结果</Empty>;
  }
  return (
    <section className="poster-grid">
      {search.data.map((item) => {
        const kind = item.mediaType || item.kind || mediaType;
        const tmdbId = item.tmdbId || item.id;
        const subscriptionId = item.subscriptionId;
        const destinationParams = new URLSearchParams(params);
        destinationParams.set("q", query);
        destinationParams.set("kind", mediaType);
        destinationParams.set("discover", "1");
        return (
          <button
            className="poster-card"
            key={`${kind}-${tmdbId}`}
            onClick={() => navigate(
              subscriptionId && kind === "movie"
                ? detailUrl("/subscriptions", subscriptionId, destinationParams)
                : tmdbDetailUrl(kind, tmdbId, destinationParams),
            )}
          >
            <div className="poster">
              <PosterImage
                src={item.posterURL || item.posterUrl}
                title={item.title || item.name}
                variant="card"
              />
              <div className="poster-badges">
                {(item.subscribed || item.subscriptionTracked) && (
                  <Status value="subscribed" label="已订阅" />
                )}
                {item.inLibrary && <Status value="ok" label="已入库" />}
              </div>
            </div>
            <strong>{item.title || item.name}</strong>
            <span>{item.year || item.releaseDate || "年份未知"}</span>
          </button>
        );
      })}
    </section>
  );
}

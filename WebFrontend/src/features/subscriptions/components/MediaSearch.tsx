import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { PosterImage } from "../../../shared/components/PosterImage";
import { Empty, ErrorState, Loading, Status } from "../../../shared/ui";
import { useDebouncedValue } from "../../../hooks";
import type { DiscoverySearchItem as TmdbSearchResult } from "../../../types";
import { detailUrl, tmdbDetailUrl } from "../../../shared/lib/detailNav";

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
  const settled = useDebouncedValue(query, 300);
  const debouncedQuery = query ? settled : "";

  const search = useQuery({
    queryKey: ["discover", mediaType, debouncedQuery],
    queryFn: ({ signal }) =>
      api<TmdbSearchResult[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(debouncedQuery)}&mediaType=${mediaType}`,
        { signal },
      ),
    enabled: Boolean(debouncedQuery),
  });
  if (!query) return null;
  if (query !== debouncedQuery) return <Loading />;
  if (search.isLoading) return <Loading />;
  if (search.error) return <>
    <ErrorState error={search.error} />
    <Button variant="outline" type="button" disabled={search.isFetching} onClick={() => void search.refetch()}>重试</Button>
  </>;
  if (!search.data?.length) {
    return <Empty>暂无结果</Empty>;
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
                title={item.title || item.name || undefined}
                variant="card"
              />
              <div className="poster-badges">
                {(item.subscribed || item.subscriptionTracked) && (
                  <Status value="subscribed" label={kind === "tv" ? "有订阅" : "已订阅"} />
                )}
                {item.inLibrary && <Status value="ok" label={kind === "tv" ? "库中有剧集" : "已入库"} />}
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

import { PosterLink } from "../../../shared/components/PosterLink";
import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { api } from "../../../api";
import { PosterImage } from "../../../shared/components/PosterImage";
import { Empty, ErrorState, Loading, Status } from "../../../shared/ui";
import { useDebouncedValue } from "../../../hooks";
import type { DiscoverySearchItem as TmdbSearchResult } from "../../../types";
import { addSubscriptionUrl, detailUrl, tmdbDetailUrl } from "../../../shared/lib/detailNav";

/**
 * TMDB 搜索结果。搜索框和媒体类型归新增页管。已订阅的电影直达订阅；
 * 剧集始终进入作品页选择季，不因其中一季已有订阅而跳过选择。
 */
export function MediaSearch({
  query,
  mediaType,
}: {
  query: string;
  mediaType: "tv" | "movie";
}) {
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
  const searchContext = new URLSearchParams({ q: query, kind: mediaType });
  const wall = usePosterListReturn(addSubscriptionUrl(searchContext), search.data?.length ?? 0,
    ["discover", mediaType, debouncedQuery]);
  searchContext.set("discover", "1");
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
    <section className="poster-grid" aria-label="搜索结果" ref={wall.grid}>
      {search.data.map((item) => {
        const kind = item.mediaType || item.kind || mediaType;
        const tmdbId = item.tmdbId || item.id;
        const subscriptionId = item.subscriptionId;
        const id = `${kind}-${tmdbId}`;
        return (
          <PosterLink
            key={id} id={id} wall={wall}
            to={subscriptionId && kind === "movie"
              ? detailUrl("/subscriptions", subscriptionId, searchContext)
              : tmdbDetailUrl(kind, tmdbId, searchContext)}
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
          </PosterLink>
        );
      })}
    </section>
  );
}

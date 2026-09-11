import { useQuery } from "@tanstack/react-query";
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
 * TMDB 搜索结果。搜索框、媒体类型和「返回我的订阅」都归订阅页管，这里只负责
 * 把结果摆出来。点一张卡片和在我的订阅里点一张卡片是同一个动作：进详情。已经
 * 订阅过的直接进那条订阅，剩下的进 TMDB 详情，在那里决定订不订。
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
  const search = useQuery({
    queryKey: ["discover", mediaType, query],
    queryFn: () =>
      api<TmdbSearchResult[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(query)}&mediaType=${mediaType}`,
      ),
  });
  if (search.isLoading) return <Loading />;
  if (search.error) return <ErrorState error={search.error} />;
  if (!search.data?.length) {
    return <Empty hint="换个关键词，或者用原名再搜一次。">暂无结果</Empty>;
  }
  return (
    <section className="poster-grid">
      {search.data.map((item) => {
        const kind = item.mediaType || item.kind || mediaType;
        const tmdbId = item.tmdbId || item.id;
        const subscriptionId = item.subscriptionId;
        return (
          <button
            className="poster-card"
            key={`${kind}-${tmdbId}`}
            onClick={() => navigate(
              subscriptionId
                ? detailUrl("/subscriptions", subscriptionId, params)
                : tmdbDetailUrl(kind, tmdbId, params),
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

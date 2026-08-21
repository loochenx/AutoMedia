import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { PosterImage } from "../components/PosterImage";
import { ActionNotice, Empty, ErrorState, Loading, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { mediaTypeLabel } from "../uiLabels";

/**
 * TMDB 搜索结果。搜索框、媒体类型和「返回我的订阅」都归订阅页管，这里只负责
 * 把结果摆出来，以及把选中的条目变成一条订阅。
 */
export function MediaSearch({
  query,
  mediaType,
}: {
  query: string;
  mediaType: "tv" | "movie";
}) {
  const [selected, setSelected] = useState<any>(null);
  const action = useActionFeedback();
  const queryClient = useQueryClient();
  const search = useQuery({
    queryKey: ["discover", mediaType, query],
    queryFn: () =>
      api<any[]>(
        `/api/v1/discovery/search?query=${encodeURIComponent(query)}&mediaType=${mediaType}`,
      ),
  });
  const detail = useQuery({
    queryKey: ["discover-detail", selected?.mediaType || mediaType, selected?.tmdbId || selected?.id],
    queryFn: () => api<any>(
      `/api/v1/discovery/${selected.mediaType || mediaType}/${selected.tmdbId || selected.id}`,
    ),
    enabled: Boolean(selected?.tmdbId || selected?.id),
  });
  return (
    <>
      <ActionNotice feedback={action.feedback} />
      {search.error && <ErrorState error={search.error} />}
      {search.isLoading && <Loading />}
      {!search.isLoading && search.data?.length === 0 && (
        <Empty hint="换个关键词，或者用原名再搜一次。">暂无结果</Empty>
      )}
      <section className="poster-grid">
        {(search.data || []).map((item: any) => (
          <button
            className="poster-card"
            key={`${item.mediaType || item.kind}-${item.id || item.tmdbId}`}
            onClick={() => setSelected(item)}
          >
            <div className="poster">
              <PosterImage
                src={item.posterURL || item.posterUrl}
                title={item.title || item.name}
                variant="card"
              />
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
              <dt>类型</dt><dd>{mediaTypeLabel(detail.data?.mediaType || selected.mediaType || selected.kind)}</dd>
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
                  // 订阅列表就在同一页的另一态里，不失效的话退回去看不到新订的这条。
                  await queryClient.invalidateQueries({ queryKey: ["subscriptions"] });
                  setSelected(null);
                  return result;
                }, "订阅已创建")}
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

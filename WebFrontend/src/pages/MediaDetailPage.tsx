import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { episodeStatusLabel } from "../uiLabels";
import { listUrl } from "./detailNav";
import { episodeProgress, mediaStatus } from "./libraryParts";
import type { LibraryDetail } from "../types";

export function MediaDetailPage() {
  const { mediaId = "" } = useParams();
  const [params] = useSearchParams();
  const client = useQueryClient();
  const action = useActionFeedback();
  const back = <DetailBackLink to={listUrl("/library", params)}>返回媒体库</DetailBackLink>;
  const detail = useQuery({
    queryKey: ["library-item", mediaId],
    queryFn: () => api<LibraryDetail>(`/api/v1/library/${mediaId}`),
    enabled: Boolean(mediaId),
  });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>媒体不存在或已被移除</Empty></>;

  const media = detail.data;
  return (
    <>
      {back}
      <PageHeader title={media.title || "媒体详情"} />
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack">
        <p>{media.overview || "暂无简介"}</p>
        <dl className="detail-grid">
          <dt>媒体库</dt><dd>{media.libraryName || "—"}</dd>
          <dt>年份</dt><dd>{media.productionYear || "—"}</dd>
          <dt>时长</dt><dd>{media.runtimeMinutes ? `${media.runtimeMinutes} 分钟` : "—"}</dd>
          <dt>状态</dt><dd>{mediaStatus(media)}</dd>
          {media.kind === "tv" && <><dt>进度</dt><dd>{episodeProgress(media)}</dd></>}
          {media.kind === "tv" && <><dt>追更</dt><dd>{media.subscriptionTracked ? "已订阅" : "未订阅"}</dd></>}
        </dl>
        <div className="button-row">
          {media.kind === "tv" && !media.subscriptionTracked && media.tmdbId && (
            <button
              className="primary"
              disabled={action.busy}
              onClick={() => void action.run(async () => {
                const result = await post(`/api/v1/library/${mediaId}/subscribe`);
                await client.invalidateQueries({ queryKey: ["library"] });
                await detail.refetch();
                return result;
              }, "追更已开始")}
            >
              追更订阅
            </button>
          )}
          {media.tmdbId && (
            <button
              disabled={action.busy}
              onClick={() => void action.run(
                () => post(`/api/v1/library/${mediaId}/scrape`),
                "已开始重新刮削",
              )}
            >
              重新刮削
            </button>
          )}
        </div>
        <h3>每集状态</h3>
        <div className="episode-grid">
          {(media.episodes || []).map((episode) => (
            <div className="episode" key={`${episode.season}-${episode.episode}`}>
              <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
              <span>{episode.title || "未命名"}</span>
              <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
            </div>
          ))}
        </div>
      </div>
    </>
  );
}

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { JobReceipt, useJobReceipt } from "../components/JobReceipt";
import { api, post } from "../api";
import { MediaOverview } from "../components/MediaOverview";
import { useRetainPosterPages } from "../components/posterReturn";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { episodeStatusLabel } from "../uiLabels";
import { listUrl } from "./detailNav";
import { episodeProgress, mediaStatus } from "./libraryParts";
import type { AsyncJobResponse, LibraryDetail } from "../types";

export function MediaDetailPage() {
  const { mediaId = "" } = useParams();
  const [params] = useSearchParams();
  const returnUrl = listUrl("/library", params);
  useRetainPosterPages(returnUrl);
  const client = useQueryClient();
  const action = useActionFeedback();
  const receipt = useJobReceipt();
  const back = <DetailBackLink to={returnUrl}>返回媒体库</DetailBackLink>;
  const detail = useQuery({
    queryKey: ["library-item", mediaId],
    queryFn: () => api<LibraryDetail>(`/api/v1/library/${encodeURIComponent(mediaId)}`),
    enabled: Boolean(mediaId),
  });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>媒体不存在或已被移除</Empty></>;

  const media = detail.data;
  const seasons = new Map<number, NonNullable<LibraryDetail["episodes"]>>();
  for (const episode of media.episodes || []) {
    if (!seasons.has(episode.season)) seasons.set(episode.season, []);
    seasons.get(episode.season)!.push(episode);
  }
  const seasonNumbers = [...seasons.keys()].sort((a, b) => a - b);
  const gapUrl = (subscriptionId: string, season?: number, episode?: number) => {
    const params = new URLSearchParams({subscriptionId});
    if(season!==undefined) params.set("season",String(season));
    if(episode!==undefined) params.set("episode",String(episode));
    return "/subscriptions/gaps?"+params.toString();
  };
  const gapScopes=media.gapScopes ?? [];
  return (
    <>
      {back}
      <PageHeader title={media.title || "媒体详情"} />
      <ActionNotice feedback={action.feedback} />
      <JobReceipt jobId={receipt.jobId} />
      <div className="detail-stack">
        <MediaOverview label="媒体概况" title={media.title} poster={media.posterURL}>
          <div className="media-overview-meta">
            <Status value={media.status || "in_library"} label={mediaStatus(media)} />
            {media.kind === "tv" && <strong>{episodeProgress(media)}</strong>}
            {media.productionYear && <span>{media.productionYear}</span>}
          </div>
          <p>{media.overview || "暂无简介"}</p>
        </MediaOverview>
        {media.kind === "tv" && (
          <section className="media-episodes">
            <div className="section-head">
              <h2>每集状态</h2>
              <span className="muted">{media.subscriptionTracked ? "已订阅追更" : "未订阅追更"}</span>
              {gapScopes.length === 1 && <Link to={gapUrl(gapScopes[0].subscriptionId)}>查看缺集</Link>}
              {gapScopes.length > 1 && <details><summary>选择订阅查看缺集</summary><ul>
                {gapScopes.map(scope=><li key={scope.subscriptionId}><Link to={gapUrl(scope.subscriptionId)}>
                  {scope.title} · {scope.season==null ? "整剧" : scope.season===0 ? "特别篇" : `第 ${scope.season} 季`}
                </Link></li>)}
              </ul></details>}
            </div>
            {!seasonNumbers.length && <Empty>还没有分集记录</Empty>}
            {seasonNumbers.map((season) => {
              const rows = seasons.get(season)!;
              const episodes = <div className="episode-grid">{rows.map((episode) => {
                const eligible = episode.aired && episode.status !== "completed" ? gapScopes.filter(
                  scope=>(scope.season==null || scope.season===episode.season) && episode.episode>=scope.startEpisode) : [];
                return <div className="episode" key={`${episode.season}-${episode.episode}`}>
                  <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
                  <span>{episode.title || "未命名"}</span>
                  <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
                  {eligible.length === 1 && <Link to={gapUrl(eligible[0].subscriptionId,episode.season,episode.episode)}>核对本集</Link>}
                </div>;
              })}</div>;
              return seasonNumbers.length === 1 ? <div key={season}>{episodes}</div> : (
                <details className="episode-season" key={season} open={season === seasonNumbers[0]}>
                  <summary><strong>{season === 0 ? "特别篇" : `第 ${season} 季`}</strong><span className="disclosure-meta">{rows.length} 集</span></summary>
                  {episodes}
                </details>
              );
            })}
          </section>
        )}
        <div className="button-row">
          {media.tmdbId && <Link className="button-link" to={`/library/upgrades?work=${media.kind}-${media.tmdbId}`}>洗版</Link>}
          {media.kind === "tv" && !media.subscriptionTracked && media.tmdbId && (
            <button
              className="primary"
              disabled={action.busy}
              onClick={() => void action.run(async () => {
                const result = await post(`/api/v1/library/${encodeURIComponent(mediaId)}/subscribe`);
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
                async ()=>{
                  const result=await post<AsyncJobResponse>(`/api/v1/library/${encodeURIComponent(mediaId)}/scrape`);
                  receipt.record(result);
                  return result;
                },
                "已提交刮削",
              )}
            >
              重新刮削
            </button>
          )}
        </div>
        <details className="secondary-details media-technical-details">
          <summary>媒体信息</summary>
          <dl className="detail-grid">
            <dt>媒体分类</dt><dd>{media.libraryName || "—"}</dd>
            <dt>年份</dt><dd>{media.productionYear || "—"}</dd>
            <dt>时长</dt><dd>{media.runtimeMinutes ? `${media.runtimeMinutes} 分钟` : "—"}</dd>
          </dl>
        </details>
      </div>
    </>
  );
}

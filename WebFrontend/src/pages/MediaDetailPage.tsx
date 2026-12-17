import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { JobReceipt, useJobReceipt } from "../components/JobReceipt";
import { api, post } from "../api";
import { MediaOverview } from "../components/MediaOverview";
import { useRetainPosterPages } from "../components/posterReturn";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { episodeStatusLabel } from "../uiLabels";
import { detailUrl, libraryOrigin, listUrl, tmdbDetailUrl } from "./detailNav";
import { episodeProgress, mediaStatus } from "./libraryParts";
import type { AsyncJobResponse, LibraryDetail } from "../types";

type Scope = NonNullable<LibraryDetail["gapScopes"]>[number];
const seasonName = (season?: number | null) => season == null ? "整剧" : season === 0 ? "特别篇" : `第 ${season} 季`;

function ScopeLink({ scopes, label, url }: { scopes: Scope[]; label: string; url: (scope: Scope) => string }) {
  if (scopes.length === 0) return null;
  if (scopes.length === 1) return <Link to={url(scopes[0])}>{label}</Link>;
  return <details><summary>{label}：选择范围</summary><ul>
    {scopes.map(scope => <li key={scope.subscriptionId}><Link to={url(scope)}>
      {scope.title} · {seasonName(scope.season)}{scope.startEpisode > 1 ? ` · 第 ${scope.startEpisode} 集起` : ""}
    </Link></li>)}
  </ul></details>;
}

export function MediaDetailPage() {
  const { mediaId = "" } = useParams();
  const [params] = useSearchParams();
  const returnUrl = listUrl("/library", params);
  useRetainPosterPages(returnUrl);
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
  const gapScopes = media.gapScopes ?? [];
  const origin = libraryOrigin(mediaId, params);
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
              <ScopeLink scopes={gapScopes} label="查看缺集" url={scope => gapUrl(scope.subscriptionId, scope.season ?? undefined)} />
            </div>
            {!seasonNumbers.length && <Empty>还没有分集记录</Empty>}
            {seasonNumbers.map((season) => {
              const rows = seasons.get(season)!;
              const seasonScopes = gapScopes.filter(scope => scope.season == null || scope.season === season);
              const seasonLink = seasonNumbers.length > 1
                ? <ScopeLink scopes={seasonScopes} label="查看本季缺集" url={scope => gapUrl(scope.subscriptionId, season)} /> : null;
              const episodes = <div className="episode-grid">{rows.map((episode) => {
                const eligible = episode.aired && episode.status !== "completed" ? seasonScopes.filter(
                  scope=>episode.episode>=scope.startEpisode) : [];
                return <div className="episode" key={`${episode.season}-${episode.episode}`}>
                  <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
                  <span>{episode.title || "未命名"}</span>
                  <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
                  <ScopeLink scopes={eligible} label="核对本集" url={scope => gapUrl(scope.subscriptionId, episode.season, episode.episode)} />
                </div>;
              })}</div>;
              return seasonNumbers.length === 1 ? <div key={season}>{episodes}</div> : (
                <details className="episode-season" key={season} open={season === seasonNumbers[0]}>
                  <summary><strong>{season === 0 ? "特别篇" : `第 ${season} 季`}</strong><span className="disclosure-meta">{rows.length} 集</span></summary>
                  {seasonLink}{episodes}
                </details>
              );
            })}
          </section>
        )}
        <div className="button-row">
          {media.tmdbId && <Link className="button-link" to={`/library/upgrades?work=${media.kind}-${media.tmdbId}`}>洗版</Link>}
          {media.kind === "tv" && media.subscriptionTracked && (
            <ScopeLink scopes={media.subscriptionScopes ?? gapScopes} label="查看订阅" url={scope => detailUrl("/subscriptions", scope.subscriptionId, origin)} />
          )}
          {media.kind === "tv" && !media.subscriptionTracked && media.tmdbId && (
            <Link className="button-link primary" to={tmdbDetailUrl("tv", media.tmdbId, origin)}>追更订阅</Link>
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

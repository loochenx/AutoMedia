import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { JobReceipt, useJobReceipt } from "../../jobs/components/JobReceipt";
import { api, post } from "../../../api";
import { MediaOverview } from "../../../shared/components/MediaOverview";
import { useRetainPosterPages } from "../../../shared/components/posterReturn";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../../../shared/ui";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { episodeCode } from "../../../uiLabels";
import { detailUrl, libraryOrigin, listUrl, tmdbDetailUrl } from "../../../shared/lib/detailNav";
import { validSeason, washWorkspaceHref } from "../../upgrades/workspace/workspaceModel";
import { mediaStatus } from "../model/libraryParts";
import type { components } from "../../../generated/api";
import type { AsyncJobResponse, LibraryDetail } from "../../../types";

type Pending = components["schemas"]["LibraryInventoryPending"];
function isPending(media: LibraryDetail | Pending): media is Pending {
  return media.inventoryState === "previous" || media.inventoryState === "unavailable";
}

type Scope = NonNullable<LibraryDetail["gapScopes"]>[number];
const seasonName = (season?: number | null) => season == null ? "整剧" : season === 0 ? "特别篇" : `第 ${season} 季`;

function ScopeLink({ scopes, label, url, prominent = false }: { scopes: Scope[]; label: string; url: (scope: Scope) => string; prominent?: boolean }) {
  if (scopes.length === 0) return null;
  if (scopes.length === 1) {
    const link = <Link to={url(scopes[0])}>{label}</Link>;
    return prominent ? <Button asChild variant="ghost">{link}</Button> : link;
  }
  return <details><summary>{label}：选择范围</summary><ul>
    {scopes.map(scope => <li key={scope.subscriptionId}><Link to={url(scope)}>
      {scope.title} · {seasonName(scope.season)}{scope.startEpisode > 1 ? ` · 第 ${scope.startEpisode} 集起` : ""}
    </Link></li>)}
  </ul></details>;
}

type Episode = NonNullable<LibraryDetail["episodes"]>[number];

function airStateOf(episode: Episode) {
  if (episode.airState) return episode.airState;
  // Legacy APIs defaulted task-only rows to aired=true, and undated cache rows to false.
  // Neither value is scheduling evidence on its own.
  const raw=episode.airDate;
  if (!raw || !/^\d{4}-\d{2}-\d{2}$/.test(raw)) return "unknown";
  const date=new Date(raw+"T00:00:00Z");
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0,10)!==raw) return "unknown";
  return episode.aired ? "due" : "scheduled";
}

export function MediaDetailPage() {
  const { mediaId = "" } = useParams();
  const [params] = useSearchParams();
  const returnUrl = listUrl("/library", params);
  useRetainPosterPages(returnUrl);
  const action = useActionFeedback();
  const receipt = useJobReceipt();
  const back = <DetailBackLink to={returnUrl}>返回媒体库</DetailBackLink>;
  const visiblePoll = useVisiblePollInterval(15000);
  const detail = useQuery({
    queryKey: ["library-item", mediaId],
    queryFn: ({ signal }) => api<LibraryDetail | Pending>(`/api/v1/library/${encodeURIComponent(mediaId)}`, { signal }),
    refetchInterval: query => query.state.data && isPending(query.state.data) ? visiblePoll : false,
    enabled: Boolean(mediaId),
  });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>媒体不存在或已被移除</Empty></>;

  const media = detail.data;
  if (isPending(media)) return <>
    {back}<PageHeader title={media.title} />
    <p role="status">{media.inventoryBlock.reason === "identity_backfill_pending" ? "正在核对剧集编号" : "正在扫描媒体目录"}</p>
    {media.previousPresentCount != null && <p>上次核对：{media.kind === "tv" ? `库中 ${media.previousPresentCount} 集` : media.previousPresentCount ? "已入库" : "未入库"}</p>}
  </>;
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
  // The stable manual executor remains the default; the staged workspace is explicitly opt-in.
  const currentSeason = validSeason(media.latestEpisodeSeason) && seasonNumbers.includes(media.latestEpisodeSeason)
    ? media.latestEpisodeSeason : seasonNumbers.length === 1 ? seasonNumbers[0] : null;
  const washLink = (season: number | null) => washWorkspaceHref(mediaId, season, params, params.get("washPreview") !== "1");
  const libraryEpisodes = media.episodes ?? [];
  const present = libraryEpisodes.filter(e => e.status === "completed").length;
  const inventoryTotal = libraryEpisodes.filter(e => e.status === "completed" || airStateOf(e) === "due").length;
  const inventoryKnown = media.expectedEpisodeCountKnown !== false && !libraryEpisodes.some(e => e.status !== "completed" && airStateOf(e) === "unknown");
  const appliesToSeason = (scope: Scope, season: number) => scope.season === season || (scope.season == null && season > 0);
  const inSubscription = (season: number, episode: number) => gapScopes.some(s =>
    appliesToSeason(s, season) && episode >= s.startEpisode);
  const scopedEpisodes = libraryEpisodes.filter(e => airStateOf(e) === "due" && inSubscription(e.season,e.episode));
  const inScope = scopedEpisodes.filter(e => e.status === "completed").length;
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
            {media.kind === "tv"
              ? <strong>{inventoryKnown && inventoryTotal ? `库中 ${present}/${inventoryTotal} 集` : `库中 ${libraryEpisodes.length ? present : media.presentEpisodeCount ?? 0} 集`}</strong>
              : <Status value={media.status || "in_library"} label={mediaStatus(media)} />}
            {media.productionYear && <span>{media.productionYear}</span>}
          </div>
          {media.kind === "tv" && <ScopeLink prominent scopes={gapScopes} label="查看订阅缺集"
            url={scope => gapUrl(scope.subscriptionId, scope.season ?? undefined)} />}
        </MediaOverview>
        {media.overview && <details className="secondary-details">
          <summary>简介</summary><p>{media.overview}</p>
        </details>}
        {media.kind === "tv" && (
          <section className="media-episodes">
            <h2>每集状态</h2>
            {gapScopes.length > 0 && <p className="muted">订阅范围：{gapScopes.map(s =>
                seasonName(s.season) + (s.startEpisode > 1 ? "第 " + s.startEpisode + " 集起" : "")).join("、")}
                {scopedEpisodes.length > 0 && ` · 已播范围已入库 ${inScope}/${scopedEpisodes.length} 集`}</p>}
            {!seasonNumbers.length && <Empty>还没有分集记录</Empty>}
            {seasonNumbers.map((season) => {
              const rows = seasons.get(season)!;
              const seasonScopes = gapScopes.filter(scope => appliesToSeason(scope, season));
              const seasonLink = seasonNumbers.length > 1
                ? <ScopeLink scopes={seasonScopes} label="查看本季缺集" url={scope => gapUrl(scope.subscriptionId, season)} /> : null;
              const episodes = <div className="episode-grid">{rows.map((episode) => {
                const air=airStateOf(episode);
                const eligible = air === "due" && episode.status !== "completed" ? seasonScopes.filter(
                  scope=>episode.episode>=scope.startEpisode) : [];
                return <div className="episode" key={`${episode.season}-${episode.episode}`}>
                  <strong>{episodeCode(episode.season, episode.episode)}</strong>
                  <span>{episode.title || "未命名"}</span>
                  <Status value={episode.status === "completed" ? "completed" : air === "due" ? "missing" : air === "scheduled" ? "not_aired" : "unknown"}
                    label={episode.status === "completed" ? "已入库" : air === "unknown" ? "未入库 · 播期未知" : air === "scheduled" ? "待播出" : inSubscription(season,episode.episode) ? "缺集" : "未入库"} />
                  <ScopeLink scopes={eligible} label="核对本集" url={scope => gapUrl(scope.subscriptionId, episode.season, episode.episode)} />
                </div>;
              })}</div>;
              return seasonNumbers.length === 1 ? <div key={season}>{episodes}</div> : (
                <details className="episode-season" key={season} open={season === seasonNumbers[0]}>
                  <summary><strong>{season === 0 ? "特别篇" : `第 ${season} 季`}</strong><span className="disclosure-meta">{rows.length} 集</span></summary>
                  {seasonLink}{media.tmdbId && <Link to={washLink(season)}>洗版本季</Link>}{episodes}
                </details>
              );
            })}
          </section>
        )}
        <div className="button-row">
          {media.tmdbId && <Button asChild variant="outline"><Link to={washLink(currentSeason)}>洗版</Link></Button>}
          {media.kind === "tv" && media.subscriptionTracked && (
            <ScopeLink scopes={media.subscriptionScopes ?? gapScopes} label="查看订阅" url={scope => detailUrl("/subscriptions", scope.subscriptionId, origin)} />
          )}
          {media.kind === "tv" && !media.subscriptionTracked && media.tmdbId && (
            <Button asChild><Link to={tmdbDetailUrl("tv", media.tmdbId, origin)}>追更订阅</Link></Button>
          )}
          {media.tmdbId && (
            <Button type="button" variant="outline"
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
            </Button>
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

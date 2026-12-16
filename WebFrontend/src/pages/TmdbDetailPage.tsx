import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { MediaOverview } from "../components/MediaOverview";
import { ActionNotice, DetailBackLink, Empty, ErrorState, type HeaderAction, Loading, PageActions, PageHeader } from "../components/UI";
import { useUnsavedChanges } from "../contexts/NavigationContext";
import { useActionFeedback, useCompactHeader, useDebouncedValue } from "../hooks";
import type {
  DiscoveryDetail as TmdbDiscoveryDetail,
  SubscriptionCreateResult,
} from "../types";
import type { components } from "../generated/api";
import { mediaTypeLabel } from "../uiLabels";
import { detailUrl, listUrl } from "./detailNav";

/**
 * TMDB 搜索结果的详情。先展示作品和订阅范围，创建后进入新订阅的详情。
 */
export function TmdbDetailPage() {
  const { mediaType = "tv", tmdbId = "" } = useParams();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const client = useQueryClient();
  const action = useActionFeedback();
  const compact = useCompactHeader();
  const submitting = useRef(false);
  const [draftSeason, setSelectedSeason] = useState<number | null>(null);
  const [startEpisode, setStartEpisode] = useState("1");
  const [range, setRange] = useState<"season" | "future" | "custom">("season");
  const kind = mediaType === "movie" ? "movie" : "tv";
  // 从搜索结果进来的占绝大多数，退回去要回到那一屏结果而不是列表；地址里的
  // "discover" 和 "q" 一起带着当时那一屏，说清楚回哪儿就行。
  const fromAdd = params.get("discover") === "1";
  const addParams = new URLSearchParams();
  const returnKeyword = params.get("q");
  const returnKind = params.get("kind");
  if (returnKeyword) addParams.set("q", returnKeyword);
  if (returnKind) addParams.set("kind", returnKind);
  const addQuery = addParams.toString();
  const backUrl = fromAdd
    ? `/subscriptions/add${addQuery ? `?${addQuery}` : ""}`
    : listUrl("/subscriptions", params);
  const back = <DetailBackLink to={backUrl}>{fromAdd ? "返回搜索结果" : "返回订阅"}</DetailBackLink>;
  const detail = useQuery({
    queryKey: ["discover-detail", kind, tmdbId],
    queryFn: ({ signal }) => api<TmdbDiscoveryDetail>(`/api/v1/discovery/${kind}/${encodeURIComponent(tmdbId)}`, { signal }),
    enabled: Boolean(tmdbId),
  });

  const seasonOptions = kind === "tv"
    ? (detail.data?.seasons || []).filter((item) => item.season > 0)
    : [];
  const defaultSeason = kind === "tv"
    ? (seasonOptions.find((item) => !item.subscriptionId)?.season ?? seasonOptions[0]?.season ?? 1)
    : null;

  const selectedSeason = draftSeason ?? defaultSeason;
  useEffect(() => {
    setSelectedSeason(null);
    setStartEpisode("1");
    setRange("season");
  }, [kind, tmdbId]);

  const currentSeason = seasonOptions.find(item => item.season === selectedSeason);
  const hasSubscription = Boolean(currentSeason?.subscriptionId || detail.data?.wholeSeriesSubscriptionId
    || (!seasonOptions.length && detail.data?.subscriptionId));
  const parsedStartEpisode = Number(startEpisode);
  const validStartEpisode = Number.isSafeInteger(parsedStartEpisode) && parsedStartEpisode >= 1;
  const requestedStart = range === "custom" && validStartEpisode ? parsedStartEpisode : 1;
  const previewStart = useDebouncedValue(requestedStart);
  const preview = useQuery({
    queryKey: ["subscription-range-preview", tmdbId, selectedSeason, previewStart],
    queryFn: ({ signal }) => api<components["schemas"]["SubscriptionRangePreview"]>(
      `/api/v1/discovery/tv/${encodeURIComponent(tmdbId)}/seasons/${selectedSeason}/subscription-preview?startEpisode=${previewStart}`,
      { signal },
    ),
    enabled: kind === "tv" && Boolean(detail.data && tmdbId && selectedSeason) && !hasSubscription,
    retry: false,
    staleTime: 15_000,
  });
  const summary = previewStart === requestedStart && !preview.isError ? preview.data : undefined;
  const followFrom = summary?.followFromEpisode ?? null;
  const normalizedStartEpisode = range === "future" ? followFrom : requestedStart;
  const validRange = range === "season" || (range === "custom" && validStartEpisode)
    || (range === "future" && followFrom !== null && !preview.isFetching);
  const { markSaved } = useUnsavedChanges(
    kind === "tv" && selectedSeason !== null && (selectedSeason !== defaultSeason || range !== "season"),
  );

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>TMDB 上找不到这个条目</Empty></>;

  const media = detail.data;
  const subscriptionId = kind === "movie" ? media.subscriptionId
    : currentSeason?.subscriptionId || media.wholeSeriesSubscriptionId
      || (seasonOptions.length === 0 ? media.subscriptionId : null);
  const subscribed = Boolean(subscriptionId || (kind === "movie" && media.subscribed));
  const actions: HeaderAction[] = subscribed ? (
    subscriptionId ? [{
      key: "open-subscription",
      label: "查看订阅",
      primary: true,
      onSelect: () => navigate(detailUrl("/subscriptions", subscriptionId, params)),
    }] : []
  ) : [{
    key: "subscribe",
    label: kind === "tv" ? "订阅本季" : "创建订阅",
    primary: true,
    disabled: action.busy || (kind === "tv" && !validRange),
    onSelect: () => {
      if (submitting.current || (kind === "tv" && (!validRange || normalizedStartEpisode === null))) return;
      submitting.current = true;
      void action.run(async () => {
        try {
          const result = await post<SubscriptionCreateResult>("/api/v1/subscriptions", {
            title: media.title || media.name,
            originalTitle: media.originalTitle,
            tmdbId: Number(media.tmdbId || tmdbId),
            kind,
            ...(kind === "movie"
              ? { season: null }
              : { season: selectedSeason ?? defaultSeason, startEpisode: normalizedStartEpisode ?? 1 }),
            posterPath: media.posterPath,
            releaseDate: media.releaseDate,
            firstAirDate: media.firstAirDate,
          });
          await client.invalidateQueries({ queryKey: ["subscriptions"] });
          await client.invalidateQueries({ queryKey: ["discover"] });
          await client.invalidateQueries({ queryKey: ["discover-detail", kind, tmdbId] });
          // 先解除离开拦截，再进入刚创建的订阅详情。
          if (result?.id) {
            markSaved();
            navigate(detailUrl("/subscriptions", result.id, params), { replace: true });
          }
          return result;
        } finally {
          submitting.current = false;
        }
      }, "订阅已创建");
    },
  }];

  return (
    <>
      {back}
      <PageHeader title={media.title || media.name || "媒体详情"} />
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack tmdb-subscription-detail">
        <MediaOverview label="作品概况" title={media.title} poster={media.posterURL}>
          <div className="media-overview-meta"><span>{mediaTypeLabel(kind)}</span><span>{media.firstAirDate || media.releaseDate}</span></div>
          <p>{media.overview || "暂无简介"}</p>
        </MediaOverview>
        {kind === "tv" && (
          <section className="subscription-confirmation" aria-labelledby="subscription-confirmation-title">
            <h2 id="subscription-confirmation-title">确认订阅范围</h2>
            <div className="subscription-season-fields">
              <label>
                订阅季
                <select
                  aria-label="订阅季"
                  value={selectedSeason ?? defaultSeason ?? 1}
                  onChange={(event) => setSelectedSeason(Number(event.target.value))}
                >
                  {(seasonOptions.length
                    ? seasonOptions
                    : [{ season: 1, episodeCount: 0, name: "第 1 季" }]
                  ).map((item) => (
                    <option key={item.season} value={item.season}>
                      {item.name || `第 ${item.season} 季`}
                      {item.episodeCount > 0 ? ` · ${item.episodeCount} 集` : ""}
                      {"subscriptionId" in item && item.subscriptionId ? " · 已订阅" : ""}
                    </option>
                  ))}
                </select>
              </label>
              {!subscribed && <label>
                追更范围
                <select value={range} onChange={event => setRange(event.target.value as typeof range)}>
                  <option value="season">补齐本季并追更</option>
                  <option value="future">仅追本季后续</option>
                  <option value="custom">自定义起始集</option>
                </select>
              </label>}
              {!subscribed && range === "custom" && <label>
                起始集数
                <input
                  aria-invalid={!validStartEpisode || undefined}
                  aria-describedby={!validStartEpisode ? "subscription-start-error" : undefined}
                  type="number"
                  min="1"
                  inputMode="numeric"
                  value={startEpisode}
                  onChange={(event) => setStartEpisode(event.target.value)}
                />
                {!validStartEpisode && <span id="subscription-start-error" className="form-error" role="alert">请输入大于或等于 1 的整数</span>}
              </label>}
            </div>
            {!subscribed && <p className="muted subscription-range-summary" aria-live="polite">
              {range === "future" ? (followFrom !== null ? `从第 ${followFrom} 集开始，不补更早的集数。`
                : preview.isFetching ? "正在核对本季排期…" : "暂不能确认后续起始集，请改用自定义范围。")
                : range === "custom" && !validStartEpisode ? "填写起始集后显示范围。"
                : preview.isFetching || previewStart !== requestedStart ? "正在预览排期和 NAS 库存…"
                : summary?.scheduleState === "known" && summary.inventoryState === "current" && summary.airedCount != null
                  && summary.presentCount != null && summary.missingCount != null
                  ? `所选范围已播 ${summary.airedCount} 集，NAS 已有 ${summary.presentCount} 集，缺 ${summary.missingCount} 集。保存后会重新核对。`
                  : summary?.inventoryState === "unavailable" ? "NAS 库存暂未核实，保存后继续核对。"
                  : "排期暂未核实，保存后继续核对。"}
            </p>}
          </section>
        )}
        {(!compact || subscribed) && <PageActions actions={actions} />}
        <details className="secondary-details">
          <summary>作品信息</summary>
          <dl className="detail-grid">
            <dt>类型</dt><dd>{mediaTypeLabel(kind)}</dd>
            <dt>TMDB ID</dt><dd>{media.tmdbId || tmdbId}</dd>
            <dt>首播</dt><dd>{media.firstAirDate || media.releaseDate || "—"}</dd>
            {media.genres?.length ? <><dt>类型标签</dt><dd>{media.genres.join("、")}</dd></> : null}
            {media.inLibrary != null && <><dt>媒体库</dt><dd>{media.inLibrary ? "已入库" : "未入库"}</dd></>}
            <dt>订阅</dt><dd>{subscribed ? "已订阅" : "未订阅"}</dd>
          </dl>
        </details>
      </div>
      {compact && !subscribed && <div className="subscription-create-footer">{actions.map(action => <button type="button" key={action.key} className="primary" disabled={action.disabled} onClick={action.onSelect}>{action.label}</button>)}</div>}
    </>
  );
}

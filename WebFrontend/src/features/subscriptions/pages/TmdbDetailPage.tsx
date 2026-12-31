import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ApiError, api, post } from "../../../api";
import { MediaOverview } from "../../../shared/components/MediaOverview";
import { ActionNotice, DetailBackLink, Empty, ErrorState, type HeaderAction, Loading, PageActions, PageHeader } from "../../../shared/ui";
import { useUnsavedChanges } from "../../../app/navigation/NavigationContext";
import { useActionFeedback, useCompactHeader, useDebouncedValue } from "../../../hooks";
import type {
  DiscoveryDetail as TmdbDiscoveryDetail,
  SubscriptionCreateResult,
} from "../../../types";
import type { components } from "../../../generated/api";
import { mediaTypeLabel } from "../../../uiLabels";
import { useRetainPosterPages } from "../../../shared/components/posterReturn";
import { addSubscriptionUrl, detailUrl, libraryOriginUrl, listUrl } from "../../../shared/lib/detailNav";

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
  const mediaOrigin = libraryOriginUrl(params);
  const backUrl = mediaOrigin ?? (fromAdd
    ? addSubscriptionUrl(params)
    : listUrl("/subscriptions", params));
  useRetainPosterPages(backUrl);
  const back = <DetailBackLink to={backUrl}>{mediaOrigin ? "返回媒体详情" : fromAdd ? "返回搜索结果" : "返回订阅"}</DetailBackLink>;
  const detail = useQuery({
    queryKey: ["discover-detail", kind, tmdbId],
    queryFn: ({ signal }) => api<TmdbDiscoveryDetail>(`/api/v1/discovery/${kind}/${encodeURIComponent(tmdbId)}`, { signal }),
    enabled: Boolean(tmdbId),
  });

  const seasonOptions = kind === "tv"
    ? (detail.data?.seasons || []).filter(item => item.season > 0 || (item.season === 0 && (item.subscriptionId || item.archivedSubscriptionId)))
    : [];
  const defaultSeason = kind === "tv"
    ? (seasonOptions.find(item => !item.subscriptionId && !item.archivedSubscriptionId)?.season ?? seasonOptions[0]?.season ?? null)
    : null;

  const selectedSeason = draftSeason ?? defaultSeason;
  useEffect(() => {
    setSelectedSeason(null);
    setStartEpisode("1");
    setRange("season");
  }, [kind, tmdbId]);

  const currentSeason = seasonOptions.find(item => item.season === selectedSeason);
  const hasSubscription = Boolean(currentSeason?.subscriptionId || detail.data?.wholeSeriesSubscriptionId);
  const archivedId = kind === "movie" ? detail.data?.archivedSubscriptionId : currentSeason?.archivedSubscriptionId;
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
    enabled: kind === "tv" && Boolean(detail.data && tmdbId && selectedSeason) && !hasSubscription && !archivedId,
    retry: false,
    staleTime: 15_000,
  });
  const summary = previewStart === requestedStart && !preview.isError ? preview.data : undefined;
  const followFrom = summary?.followFromEpisode ?? null;
  const normalizedStartEpisode = range === "future" ? followFrom : requestedStart;
  const validRange = Boolean(currentSeason) && selectedSeason !== null && selectedSeason > 0 && (range === "season" || (range === "custom" && validStartEpisode)
    || (range === "future" && followFrom !== null && !preview.isFetching));
  const { markSaved } = useUnsavedChanges(
    kind === "tv" && !hasSubscription && !archivedId && selectedSeason !== null && (selectedSeason !== defaultSeason || range !== "season"),
  );

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>TMDB 上找不到这个条目</Empty></>;

  const media = detail.data;
  const subscriptionId = kind === "movie" ? media.subscriptionId
    : currentSeason?.subscriptionId || media.wholeSeriesSubscriptionId;
  const subscribed = Boolean(subscriptionId || (kind === "movie" && media.subscribed));
  const activeOrArchived = subscribed || Boolean(archivedId);
  const availableRecord = subscriptionId || archivedId;
  const openRecord = (id: string) => {
    markSaved();
    navigate(detailUrl("/subscriptions", id, params));
  };
  const actions: HeaderAction[] = activeOrArchived ? (
    availableRecord ? [{
      key: "open-subscription",
      label: subscriptionId ? "查看订阅" : "查看归档订阅",
      primary: true,
      onSelect: () => openRecord(availableRecord),
    }] : []
  ) : [{
    key: "subscribe",
    label: kind === "tv" ? "订阅本季" : "创建订阅",
    primary: true,
    disabled: action.busy || (kind === "tv" && !validRange),
    onSelect: () => {
      if (submitting.current || (kind === "tv" && (!validRange || normalizedStartEpisode === null))) return;
      submitting.current = true;
      // A concurrent archive can change the default season; keep the one the user confirmed.
      if (kind === "tv") setSelectedSeason(selectedSeason);
      void action.run(async () => {
        try {
          const result = await post<SubscriptionCreateResult>("/api/v1/subscriptions/create-only", {
            title: media.title || media.name,
            originalTitle: media.originalTitle,
            tmdbId: Number(media.tmdbId || tmdbId),
            kind,
            ...(kind === "movie"
              ? { season: null }
              : { season: selectedSeason ?? defaultSeason, startEpisode: normalizedStartEpisode ?? 1, syncEpisodes: true, ...(range === "future" ? { futureOnly: true } : {}) }),
            posterPath: media.posterPath,
            releaseDate: media.releaseDate,
            firstAirDate: media.firstAirDate,
          });
          await client.invalidateQueries({ queryKey: ["subscriptions"] });
          await client.invalidateQueries({ queryKey: ["discover"] });
          await client.invalidateQueries({ queryKey: ["library-item"], refetchType: "none" });
          await client.invalidateQueries({ queryKey: ["library"], refetchType: "none" });
          await client.invalidateQueries({ queryKey: ["discover-detail", kind, tmdbId] });
          // 先解除离开拦截，再进入刚创建的订阅详情。
          if (result?.id) {
            markSaved();
            navigate(detailUrl("/subscriptions", result.id, params), { replace: true });
          }
          return result;
        } catch (error) {
          if (error instanceof ApiError && error.status === 409) await Promise.all([detail.refetch(), preview.refetch()]);
          if (error instanceof ApiError && (error.status === 404 || error.status === 405)) {
            throw new Error("当前服务不支持仅创建新订阅，请更新服务后再试。", {cause:error});
          }
          throw error;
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
          {media.overview && <p>{media.overview}</p>}
        </MediaOverview>
        {kind === "tv" && (
          <section aria-labelledby="subscription-confirmation-title">
            <h2 id="subscription-confirmation-title">确认订阅范围</h2>
            <div className="subscription-season-fields">
              <Label>
                订阅季
                <NativeSelect
                  aria-label="订阅季"
                  value={selectedSeason ?? ""}
                  disabled={action.busy}
                  onChange={(event) => {
                    setSelectedSeason(Number(event.target.value));
                    setRange("season");
                    setStartEpisode("1");
                  }}
                >
                  {!seasonOptions.length && <option value="">季信息待核对</option>}
                  {seasonOptions.map((item) => (
                    <option key={item.season} value={item.season}>
                      {item.name || (item.season === 0 ? "特别篇" : `第 ${item.season} 季`)}
                      {item.episodeCount > 0 ? ` · ${item.episodeCount} 集` : ""}
                      {item.subscriptionId ? " · 已订阅" : item.archivedSubscriptionId ? " · 已归档" : ""}
                    </option>
                  ))}
                </NativeSelect>
              </Label>
              {!activeOrArchived && currentSeason && <Label>
                追更范围
                <NativeSelect disabled={action.busy} value={range} onChange={event => setRange(event.target.value as typeof range)}>
                  <option value="season">补齐本季并追更</option>
                  <option value="future">仅追本季后续</option>
                  <option value="custom">自定义起始集</option>
                </NativeSelect>
              </Label>}
              {!activeOrArchived && range === "custom" && <Label>
                起始集数
                <Input
                  disabled={action.busy}
                  aria-invalid={!validStartEpisode || undefined}
                  aria-describedby={!validStartEpisode ? "subscription-start-error" : undefined}
                  type="number"
                  min="1"
                  inputMode="numeric"
                  value={startEpisode}
                  onChange={(event) => setStartEpisode(event.target.value)}
                />
                {!validStartEpisode && <span id="subscription-start-error" className="form-error" role="alert">请输入大于或等于 1 的整数</span>}
              </Label>}
            </div>
            {!activeOrArchived && currentSeason && <p className="muted">订阅后将定期核对 TMDB，自动追更范围内的已播分集。可在订阅设置中关闭。</p>}
            {!activeOrArchived && currentSeason && <p className="muted subscription-range-summary" aria-live="polite">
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
        {kind === "tv" && !seasonOptions.length && !subscribed && <p>尚未确认可订阅的季，未创建订阅。</p>}
        {!subscribed && archivedId && <p>此范围已归档，可在原订阅中恢复。</p>}
        {kind === "tv" && !activeOrArchived && media.archivedSubscriptionId && (
          <p>另有已归档的整剧订阅。<Link to={detailUrl("/subscriptions", media.archivedSubscriptionId, params)}>查看整剧归档</Link></p>
        )}
        {(!compact || activeOrArchived) && <PageActions actions={actions} />}
        <details className="secondary-details">
          <summary>作品信息</summary>
          <dl className="detail-grid">
            <dt>类型</dt><dd>{mediaTypeLabel(kind)}</dd>
            <dt>TMDB ID</dt><dd>{media.tmdbId || tmdbId}</dd>
            <dt>首播</dt><dd>{media.firstAirDate || media.releaseDate || "—"}</dd>
            {media.genres?.length ? <><dt>类型标签</dt><dd>{media.genres.join("、")}</dd></> : null}
            {media.inLibrary != null && <><dt>媒体库</dt><dd>{media.inLibrary ? (kind === "tv" ? "库中有剧集" : "已入库") : "未入库"}</dd></>}
            <dt>订阅</dt><dd>{subscribed ? "已订阅" : archivedId ? "已归档" : "未订阅"}</dd>
          </dl>
        </details>
      </div>
      {compact && !activeOrArchived && <div className="subscription-create-footer">{actions.map(action => <Button type="button" key={action.key} disabled={action.disabled} onClick={action.onSelect}>{action.label}</Button>)}</div>}
    </>
  );
}

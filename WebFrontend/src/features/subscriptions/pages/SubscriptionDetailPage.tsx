import { NativeCheckbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useRetainPosterPages } from "../../../shared/components/posterReturn";
import { AiringObservation } from "../components/AiringObservation";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { episodeWorkActive } from "../../episodes/episodeWork";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Layers, PackagePlus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../../../api";
import { decisionHref,useDecisionLinks } from "../../jobs/decisionInbox";
import { EpisodeIdentityMapping } from "../../episodes/components/EpisodeIdentityPanel";
import { MediaOverview } from "../../../shared/components/MediaOverview";
import { useIgnoreDraftParams } from "../../../app/navigation/DraftContext";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, type HeaderAction, Loading, PageActions, PageHeader, Status, useConfirm } from "../../../shared/ui";
import { useActionFeedback, useCompactHeader, useVisiblePollInterval } from "../../../hooks";
import type { components } from "../../../generated/api";
import type { EpisodeWorkView, SubscriptionDetail, SubscriptionEpisode } from "../../../types";
import { dateTimeLabel, episodeCode } from "../../../uiLabels";
import { PackFillDialog } from "../components/packParts";
import { addSubscriptionUrl, gapOriginUrl, libraryOriginUrl, listUrl } from "../../../shared/lib/detailNav";
import { subscriptionPresentation } from "../model/subscriptionParts";
import { EpisodeCard, EpisodeSection, episodeBucket } from "../components/EpisodeGrid";
import { SubscriptionInventoryNotice } from "../components/SubscriptionInventoryNotice";
import { SubscriptionTaskHistory } from "../components/SubscriptionTaskHistory";
import { SubscriptionPreferences, type PreferenceChanges } from "../components/SubscriptionPreferences";
import { readJobSubscriptionVisit } from "../../jobs/jobSubscriptionVisit";
import { jobDetailUrl } from "../../jobs/presentation";
import { PriorFileRecord } from "../../jobs/components/PriorFileRecord";
import { fileReviewSuccessMessage } from "../../jobs/fileReviewReceipt";
import { useVerifiedFileReceipt } from "../../jobs/fileReviewState";
import { candidateDialogTitle, SubscriptionCandidates, TransferFileDialog } from "../components/TransferFilePicker";

const refreshResultLabels: Record<string, string> = {
  eligible: "等待刷新",
  running: "正在刷新",
  queried: "已检索",
  cached: "命中缓存",
  manual_cached: "手动预热命中缓存",
  deferred: "退避等待",
  failed: "刷新失败",
  skipped: "已跳过",
};

function refreshResultLabel(value?: string | null): string {
  if (!value) return "尚未执行";
  return refreshResultLabels[value] || "状态未知";
}

export function SubscriptionDetailPage() {
  const { subscriptionId = "" } = useParams();
  return <SubscriptionDetailPageContent key={subscriptionId} subscriptionId={subscriptionId} />;
}

function SubscriptionDetailPageContent({ subscriptionId }: { subscriptionId: string }) {
  const [params, setSearchParams] = useSearchParams();
  const compact = useCompactHeader();
  const fromArchived = params.get("fromArchived") === "1";
  const subscriptionListPath = fromArchived ? "/subscriptions/archived" : "/subscriptions";
  const posterListUrl = params.get("discover") === "1" ? addSubscriptionUrl(params) : listUrl(subscriptionListPath, params);
  useRetainPosterPages(posterListUrl);
  const location=useLocation();
  const { state: returnState }=location;
  const navigate=useNavigate();
  const urlAction=params.get("action") || "";
  useIgnoreDraftParams(["packOp"], urlAction === "pack");
  const episodeAction=["candidates","files","check-transfer"].includes(urlAction) || (urlAction==="mapping" && params.has("episode"));
  const canonical=useDecisionLinks(episodeAction);
  const decide = (episode: SubscriptionEpisode) => navigate(
    decisionHref("media:" + episode.taskId, undefined, undefined, location.pathname + location.search),
    {
      state: {
        backgroundLocation: location,
        decisionReturn: location.pathname + location.search,
        decisionReturnState: returnState,
      },
    },
  );
  const setParams: typeof setSearchParams = (next, options) => setSearchParams(next, { ...options, state: returnState });
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const candidateTaskId = params.get("task");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const focusEpisode = params.get("episode");
  const entry = returnState?.fileReviewEntry;
  const scopedResult = useVerifiedFileReceipt(entry?.subscriptionId === subscriptionId && entry?.episode === focusEpisode ? returnState.fileReview : null);
  const resultReceipt = scopedResult.verified;
  const visibleInventoryPoll = useVisiblePollInterval(15000);
  const mediaOrigin = libraryOriginUrl(params);
  const gapOrigin = gapOriginUrl(params, returnState?.gapSearch);
  const visit = readJobSubscriptionVisit(returnState, subscriptionId, focusEpisode);
  const back = visit ? (
    <DetailBackLink to={visit.to} state={visit.state}>返回任务详情</DetailBackLink>
  ) : typeof returnState?.episodeActionBack === "string" && /^\/jobs\/[^/]+$/.test(returnState.episodeActionBack) ? (
    <Link className="detail-back" to={returnState.episodeActionBack} state={returnState.jobReturnState}>返回任务详情</Link>
  ) : gapOrigin ? (
    <DetailBackLink to={gapOrigin} state={returnState?.rowAnchor ? {rowAnchor:returnState.rowAnchor} : undefined}>返回缺集管理</DetailBackLink>
  ) : (
    <DetailBackLink to={mediaOrigin ?? posterListUrl}>
      {mediaOrigin ? "返回媒体详情" : params.get("discover") === "1" ? "返回搜索结果" : fromArchived ? "返回已归档" : "返回我的订阅"}
    </DetailBackLink>
  );
  const detail = useQuery({
    queryKey: ["subscription", subscriptionId],
    queryFn: ({ signal }) => api<SubscriptionDetail>(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}`, { signal }),
    enabled: Boolean(subscriptionId),
    refetchInterval: query => query.state.data?.inventoryState === "unavailable" || query.state.data?.inventoryState === "previous"
      || ["queued", "running", "waiting_retry"].includes(query.state.data?.initialReconcileState ?? "")
      || query.state.data?.episodes?.some(episode => episodeWorkActive(episode.episodeWork)
        || episode.resourceWait?.reason === "source_numbering") ? visibleInventoryPoll : false,
  });
  const episodeWork = useQuery({
    queryKey: ["episode-work", detail.data?.tmdbId],
    queryFn: () => api<EpisodeWorkView>(`/api/v1/episode-identities/${detail.data!.tmdbId}`),
    enabled: detail.data?.kind === "tv" && (settingsOpen || params.get("action") === "mapping"),
  });
  const grid = useRef<HTMLDivElement | null>(null);
  const scrolledTo = useRef<string | null>(null);
  const episodesLoaded = detail.data?.episodes;
  useEffect(() => {
    if (!focusEpisode) { scrolledTo.current = null; return; }
    if (!episodesLoaded) return;
    if (scrolledTo.current === focusEpisode) return;
    const card = grid.current?.querySelector<HTMLElement>(`[data-episode="${CSS.escape(focusEpisode)}"]`);
    if (!card) return;
    card.focus({ preventScroll: true });
    if (document.activeElement !== card) return;
    scrolledTo.current = focusEpisode;
    card.scrollIntoView({ block: "center", behavior: "instant" });
  }, [focusEpisode, episodesLoaded]);
  const refresh = async (fileTask?: components["schemas"]["TransferFileReviewTask"]) => {
    const updatedSubscriptionId = fileTask?.subscriptionId ?? subscriptionId;
    const updatedTaskId = fileTask?.taskId ?? candidateTaskId;
    await Promise.all([
      client.invalidateQueries({ queryKey: ["subscriptions"] }),
      client.invalidateQueries({ queryKey: ["subscription", updatedSubscriptionId], exact: true }),
      client.invalidateQueries({ queryKey: ["subscription-history", updatedSubscriptionId] }),
      client.invalidateQueries({ queryKey: ["jobs"], refetchType: "none" }),
      client.invalidateQueries({ queryKey: ["job-summary"], refetchType: "none" }),
      client.invalidateQueries({ queryKey: ["decision-inbox"] }),
      client.invalidateQueries({ queryKey: ["dashboard"], refetchType: "none" }),
      ...(updatedTaskId ? [client.invalidateQueries({ queryKey: ["job", `media:${updatedTaskId}`], exact: true })] : []),
    ]);
  };

  const refreshScope = () => Promise.all([
    refresh(),
    ...["discover-detail", "discover", "library-item", "library"].map(key =>
      client.invalidateQueries({ queryKey: [key], refetchType: "none" })),
  ]);

  const closeCandidates = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("task");
    next.delete("scan");
    // Closing an uncertain submission must not discard the only read-only recovery handle.
    next.delete("action");
    return next;
  }, { replace: true });

  const openPack = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.set("action", "pack");
    return next;
  });

  const finishPack = (transferId?: string) => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("action");
    next.delete("scan");
    next.delete("packOp");
    if (transferId) next.set("packBatch", transferId);
    else next.delete("packBatch");
    return next;
  }, { replace: true });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>订阅不存在或已被清理</Empty></>;

  if(episodeAction && canonical===undefined) return <>{back}<Loading /></>;
  const matchingEpisodes = [...(detail.data.episodes || []), ...(detail.data.movieTask ? [detail.data.movieTask] : [])].filter(row =>
    row.taskId && (!candidateTaskId || row.taskId === candidateTaskId) && (!focusEpisode || row.season + "x" + row.episode === focusEpisode));
  const exactEpisode = matchingEpisodes.length === 1 && (candidateTaskId || focusEpisode) ? matchingEpisodes[0] : null;
  const priorFile = exactEpisode?.failure?.code === "identity_prior_acquisition_requires_reconciliation" || exactEpisode?.watchReason === "incomplete_history";
  if (episodeAction && candidateTaskId && !exactEpisode) return <>{back}<Empty>这项待办已结束或无法对应到本集</Empty><Button variant="outline" onClick={closeCandidates}>查看订阅</Button></>;
  if (episodeAction && exactEpisode?.watchReason === "historical_transfer")
    return <>{back}<Empty>{exactEpisode.functionLabel || "历史转存结果未核实，暂不补集"}</Empty><Button variant="outline" onClick={closeCandidates}>查看订阅</Button></>;
  if(episodeAction && canonical){
    const candidates=matchingEpisodes;
    const origin=new URLSearchParams(params);
    origin.delete("action");origin.delete("task");
    const to=location.pathname+(origin.size?"?"+origin:"");
    if(candidates.length!==1 || (!candidateTaskId && !focusEpisode))
      return <>{back}<Empty>这项待办已结束或无法对应到本集</Empty><Link to={to}>查看订阅</Link></>;
    if (priorFile && candidates[0].taskId) return <Navigate replace to={jobDetailUrl("media:" + candidates[0].taskId)}
      state={{ subscriptionBack: to, subscriptionParentState: returnState, showPriorFile: candidates[0].taskId }} />;
    if (urlAction === "candidates" && candidates[0].watchReason === "no_selectable_source")
      return <Navigate replace to={jobDetailUrl("media:" + candidates[0].taskId)} state={{ subscriptionBack: to }} />;
    return <Navigate replace to={decisionHref("media:"+candidates[0].taskId,undefined,undefined,to)} state={{
      ...returnState,decisionReturn:to,decisionReturnState:returnState,
    }}/>;
  }
  const archived = Boolean(detail.data.archivedAt);
  const active = !archived && detail.data.enabled !== false && detail.data.enabled !== 0;
  const canEdit = !archived;
  const previousInventory = detail.data.inventoryState === "previous";
  const inventoryAvailable = detail.data.inventoryState !== "unavailable" && !previousInventory;
  const updateSubscription = async (changes: { syncEpisodes?: boolean; enabled?: boolean; season?: number; wholeSeries?: boolean; startEpisode?: number } | PreferenceChanges) => {
    await api(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}`, { method: "PUT", body: JSON.stringify(changes) });
    await refresh();
  };
  const { badge, upcomingRelease } = subscriptionPresentation(detail.data);
  const { season, startEpisode, initialReconcileState: initial } = detail.data;
  const isSeries = (detail.data.kind || "tv") === "tv";
  const waitingResource = (detail.data.episodes || []).filter(
    (episode) => episode.watchReason !== "historical_transfer" && (episode.status === "waiting_resource"
      || (episode.status === "missing" && (episode.airState === "due" || episode.aired))),
  ).length;
  const scopedEpisodes = (detail.data.episodes || []).filter(
    (episode) => (season == null || episode.season === season)
      && episode.episode >= (startEpisode || 1),
  );
  const airedEpisodes = scopedEpisodes.filter(episode => episode.airState === "due" || (episode.airState == null && episode.aired));
  // All v7 detail rows are scoped coordinates; inventory is not evidence of a broadcast date.
  const unknownAirDates = scopedEpisodes.filter(episode => episode.airState === "unknown").length;
  const importedEpisodes = detail.data.presentCount ?? scopedEpisodes.filter((episode) => episode.inventoryState === "present").length;
  const expectedEpisodes = detail.data.expectedCount ?? airedEpisodes.length;
  const missingEpisodes = detail.data.missingCount ?? airedEpisodes.filter((episode) => episode.inventoryState === "missing").length;
  const subscriptionRange = isSeries
    ? [season == null ? "整剧" : `第 ${season} 季`, `从第 ${detail.data.startEpisode || 1} 集开始`].join(" · ")
    : (upcomingRelease || detail.data.releaseDate || "电影");
  const warnings = (detail.data.episodes || []).filter(episode => episode.numberingWarning);
  const attentionCount = (detail.data.episodes || []).filter(
    (episode) => episodeBucket(episode) === "attention",
  ).length;
  const bucket = params.get("ep")
    || (attentionCount > 0 && !focusEpisode ? "attention" : "all");
  const refreshResources = () => void action.run(async () => {
    const result = await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/prewarm`);
    await refresh();
    return result;
  }, "刷新已开始");
  const openMapping = (episode?: SubscriptionEpisode) => setParams(current => {
    const next = new URLSearchParams(current);
    if (episode) next.set("episode", `${episode.season}x${episode.episode}`);
    next.set("action", "mapping");
    return next;
  });
  const actions: HeaderAction[] = [
    ...(active ? [{
      key: "reconcile",
      label: "缺集核对",
      icon: <RefreshCw size={16} />,
      primary: true,
      disabled: action.busy || Boolean(detail.data.inventoryBlock?.reconcileJobId),
      onSelect: () => void action.run(
        async () => {
          const result = await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/reconcile`);
          if (!inventoryAvailable) await refresh();
          return result;
        }, inventoryAvailable ? "已安排核对" : "已排队，库存恢复后继续核对",
      ),
    }] : []),
    ...(active ? [{
      key: "prewarm",
      label: "资源刷新",
      icon: <Search size={16} />,
      hint: "只为这一部向 PanSou 查一轮，补充候选资源；不动 115。",
      overflow: true,
      disabled: action.busy,
      onSelect: refreshResources,
    }] : []),
    ...(active && waitingResource > 0 && !params.get("packOp") ? [{
      key: "pack-fill",
      label: "手动补集",
      icon: <PackagePlus size={16} />,
      overflow: true,
      disabled: action.busy,
      onSelect: openPack,
    }] : []),
    ...(isSeries ? [{
      key: "mapping",
      label: "剧集映射",
      icon: <Layers size={16} />,
      overflow: true,
      onSelect: () => openMapping(),
    }] : []),
    ...(canEdit ? [{
      key: "pause",
      label: active ? "暂停订阅" : "恢复追更",
      primary: !active,
      overflow: active,
      disabled: action.busy,
      onSelect: () => void action.run(() => updateSubscription({ enabled: !active }), active ? "已暂停" : "已恢复"),
    }] : []),
    ...(active ? [{
      key: "restart",
      label: "重跑整条订阅",
      icon: <RotateCcw size={16} />,
      overflow: true,
      danger: true,
      disabled: action.busy,
      onSelect: () => confirmation.ask({
        title: "重跑整条订阅",
        message: "重新核对缺集并尝试获取，保留历史记录和已入库文件。",
        confirmLabel: "重跑",
        onConfirm: () => void action.run(async () => {
          const result = await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/restart`);
          await refresh();
          return result;
        }, "已安排重跑"),
      }),
    }] : []),
    ...(archived ? [{
      key: "restore",
      label: "恢复订阅",
      primary: true,
      disabled: action.busy,
      onSelect: () => void action.run(async () => {
        const result = await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/restore`);
        await refreshScope();
        return result;
      }, "订阅已恢复"),
    }] : [{
      key: "archive",
      label: "归档",
      icon: <Archive size={16} />,
      hint: "停止派新任务，已入库的和历史记录都留着。",
      danger: true,
      overflow: true,
      onSelect: () => confirmation.ask({
        title: "归档订阅",
        message: "停止新任务，保留历史。",
        confirmLabel: "归档",
        onConfirm: () => void action.run(async () => {
          const result = await api(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}`, { method: "DELETE" });
          await refreshScope();
          return result;
        }, "已归档"),
      }),
    }]),
  ];

  const taskActions = {
    onReviewNumbering: (episode:SubscriptionEpisode)=>canonical && episode.taskId ? decide(episode) : openMapping(episode),
    onRefreshResources: active ? refreshResources : undefined,
    onRetry: (taskId: string) => void action.run(async () => {
      const result = await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/retry`);
      await refresh();
      return result;
    }, "已重新进入队列"),
    onCancel: (taskId: string) => void action.run(async () => {
      const result = await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`);
      await refresh();
      return result;
    }, "已取消本次任务"),
    onResearch: (taskId: string) => void action.run(async () => {
      const result = await post<{ candidateCount: number }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/candidates/refresh`);
      await refresh();
      return result;
    }, (result) => result?.candidateCount
      ? `已匹配到 ${result.candidateCount} 条候选，可以选源了`
      : "资源库里仍没有覆盖这一集的资源"),
    onSelectSource: (episode: SubscriptionEpisode) => canonical && episode.taskId ? decide(episode) : setParams((current) => {
      const next = new URLSearchParams(current);
      if (isSeries) next.set("episode", `${episode.season}x${episode.episode}`);
      next.set("task", episode.taskId!);
      next.set("action", "candidates");
      return next;
    }),
    onConfirmFile: (episode: SubscriptionEpisode) => canonical && episode.taskId ? decide(episode) : setParams((current) => {
      const next = new URLSearchParams(current);
      if (isSeries) next.set("episode", `${episode.season}x${episode.episode}`);
      next.set("task", episode.taskId!);
      next.set("action", episode.failure?.code === "transfer_timeout" ? "check-transfer" : "files");
      return next;
    }),
  };

  return (
    <>
      {back}
      <ReviewNextLink/>
      {scopedResult.receipt && !resultReceipt && <p role="status">{scopedResult.reading ? "正在核对提交结果…" : <>
        暂时无法核对提交结果。 <Button variant="outline" onClick={() => void scopedResult.retry()}>重新读取</Button>
      </>}</p>}
      {resultReceipt && <p className="action-notice success" role="status">
        {(resultReceipt.subscriptionId !== subscriptionId || `${resultReceipt.season}x${resultReceipt.episode}` !== focusEpisode) &&
          <>{episodeCode(resultReceipt.season,resultReceipt.episode)} · </>}{fileReviewSuccessMessage(resultReceipt.kind)}{" "}
        <Link to={jobDetailUrl(resultReceipt.jobId)} state={{
          fileReceiptOrigin: { receipt: resultReceipt, parent: {
            subscriptionBack: resultReceipt.subscriptionId === subscriptionId && `${resultReceipt.season}x${resultReceipt.episode}` === focusEpisode
              ? location.pathname + location.search
              : `/subscriptions/${encodeURIComponent(resultReceipt.subscriptionId)}?episode=${resultReceipt.season}x${resultReceipt.episode}`,
            // The opened subscription is a separate return context, not the acted-on task.
            fileReviewEntryBack: { scope: resultReceipt.scope, url: location.pathname + location.search, state: returnState },
          } },
        }}>查看任务结果</Link>
        {resultReceipt.subscriptionId !== subscriptionId && <> · <Link to={`/subscriptions/${encodeURIComponent(resultReceipt.subscriptionId)}?episode=${resultReceipt.season}x${resultReceipt.episode}`}>查看对应订阅</Link></>}
      </p>}
      <PageHeader title={detail.data.title || "订阅详情"} actions={compact ? [] : actions} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {!params.get("action") && (params.get("packOp")
        ? <Button type="button" variant="outline" onClick={openPack}>核对上次补集</Button>
        : params.get("packBatch") && <Link to={"/resources/transfers/"+encodeURIComponent(params.get("packBatch")!)}>查看本次获取批次</Link>)}
      <div className="detail-stack">
        {!inventoryAvailable && <SubscriptionInventoryNotice block={detail.data.inventoryBlock} previous={previousInventory} />}
        {isSeries && initial && initial !== "succeeded" && !detail.data.archivedAt && (
          <p className="muted" role="status">
            {initial === "queued" ? "首次核对已排队。"
              : initial === "running" ? "正在首次核对已播范围和 NAS 库存。"
              : initial === "waiting_retry" ? "首次核对暂未完成，系统会重试。"
              : initial === "failed" || initial === "cancelled" ? "首次核对未完成，可在任务中查看原因。"
              : "首次核对尚未完成。"}
          </p>
        )}
        <MediaOverview label="订阅概况" title={detail.data.title} poster={detail.data.posterURL}>
          <div className="media-overview-meta">
            {badge && <Status {...badge} />}
            <span>{subscriptionRange}</span>
          </div>
          {isSeries && (
            <dl className="subscription-counts">
              {(inventoryAvailable || previousInventory) && <><div><dt>{previousInventory ? "上次已入库" : "已入库"}</dt><dd>{importedEpisodes} 集</dd></div>
              <div><dt>{previousInventory ? "上次缺少" : "缺少"}</dt><dd>{missingEpisodes} 集</dd></div></>}
              {unknownAirDates > 0
                ? <div><dt>已记录分集</dt><dd>{scopedEpisodes.length} 集</dd></div>
                : <div><dt>已确认播出</dt><dd>{expectedEpisodes} 集</dd></div>}
            </dl>
          )}
          {isSeries && unknownAirDates > 0 && <p className="muted">已确认播出 {expectedEpisodes} 集，{unknownAirDates} 集暂无播出日期。</p>}
        </MediaOverview>
        {isSeries && detail.data.airingObservation && <AiringObservation observation={detail.data.airingObservation} />}
        {compact && <PageActions actions={actions}/>}
        {typeof detail.data.overview === "string" && detail.data.overview && <details className="secondary-details">
          <summary>简介</summary><p>{detail.data.overview}</p>
        </details>}
        {isSeries ? <section className="subscription-episodes">
          <h2>分集状态</h2>
          {warnings.length > 0 && <details className="secondary-details">
            <summary>跨季编号需核对 · {warnings.length} 集</summary>
            <p>请对照原文件和入库编号。已有文件会保留，请勿按集号批量覆盖。</p>
            {warnings.map(row => <p className="break-all" key={row.season + "-" + row.episode}>
              <strong>已入库 {episodeCode(row.season, row.episode)}</strong> · {row.numberingWarning}
            </p>)}
          </details>}
          {inventoryAvailable && detail.data.episodes.some((episode) => episode.deliveryReceipt) && (
            <details className="secondary-details" aria-label="NAS 入库回执"><summary>入库回执</summary>
              <p>回执只确认 STRM 已写入 NAS，不代表播放器已收录。</p>
              {detail.data.deliveryBatches?.map(({ episodes }) => (
                <details key={episodes.map(({ season, episode }) => `${season}x${episode}`).join(";")}>
                  <summary>同一次转存 · {episodes.length} 集</summary>
                  <p>{episodes.map(({ season, episode }) => episodeCode(season, episode)).join("、")}</p>
                </details>
              ))}
            </details>
          )}
          <EpisodeSection
            episodes={detail.data.episodes || []}
            bucket={bucket}
            onBucket={(value) => setParams((current) => {
              const next = new URLSearchParams(current);
              next.set("ep", value);
              return next;
            })}
            focusEpisode={focusEpisode}
            gridRef={grid}
            busy={action.busy}
            {...taskActions}
          />
        </section> : detail.data.movieTask && (
          <section className="subscription-episodes">
            <h2>电影任务</h2>
            <EpisodeCard episode={detail.data.movieTask} focused={false} busy={action.busy} movie {...taskActions} />
          </section>
        )}
        <details className="secondary-details subscription-settings" onToggle={(event) => { if (event.target === event.currentTarget) setSettingsOpen(event.currentTarget.open); }}>
          <summary>订阅设置与资源状态</summary>
          {isSeries && canEdit && <form className="subscription-season-fields" key={`${season}:${startEpisode}`} onSubmit={(event) => {
            event.preventDefault();
            const values = new FormData(event.currentTarget);
            const selected = String(values.get("season") || "");
            void action.run(() => updateSubscription({
              ...(selected === "" ? { wholeSeries: true } : { season: Number(selected) }),
              startEpisode: Number(values.get("startEpisode")),
              ...(values.has("syncEpisodes") !== Boolean(detail.data?.syncEpisodes) ? { syncEpisodes: values.has("syncEpisodes") } : {}),
            }), "已保存订阅范围", { commitDraft: true, target: event.currentTarget });
          }}>
            <Label>订阅季<Input type="number" min="0" name="season" placeholder="整剧" defaultValue={season ?? ""} /></Label>
            <Label>起始集<Input type="number" min="1" name="startEpisode" required defaultValue={startEpisode || 1} /></Label>
            <Label><NativeCheckbox name="syncEpisodes" defaultChecked={detail.data.syncEpisodes} />定期核对 TMDB 并追更新增分集</Label>
            <Button variant="outline" type="submit" disabled={action.busy}>保存范围</Button>
          </form>}
          {canEdit ? <SubscriptionPreferences subscription={detail.data} onSave={updateSubscription} />
            : <p className="muted">选源偏好随归档保留，恢复订阅后可修改。</p>}
          <dl className="detail-grid">
            <dt>活动任务</dt><dd>{detail.data.activeTaskCount || 0}</dd>
            <dt>资源刷新</dt><dd>{refreshResultLabel(detail.data.resourceRefresh?.lastResult)}</dd>
            <dt>下次可刷新</dt><dd>{dateTimeLabel(detail.data.resourceRefresh?.nextEligibleAt)}</dd>
            {episodeWork.data && <>
              <dt>剧集映射</dt>
              <dd>主 TMDB {episodeWork.data.primaryTmdbId || "待确认"}</dd>
            </>}
          </dl>
        </details>
        <SubscriptionTaskHistory key={subscriptionId} subscriptionId={subscriptionId} isSeries={isSeries} />
      </div>
      {params.get("action") === "mapping" && (
        <Dialog
          title="剧集映射"
          onClose={closeCandidates}
        >
          <EpisodeIdentityMapping tmdbId={detail.data.tmdbId} />
        </Dialog>
      )}
      {params.get("action") === "pack" && (
        <Dialog
          title={`手动补集 · 还缺 ${waitingResource} 集`}
          initialFocus="#pack-url"
          onClose={closeCandidates}
        >
          <PackFillDialog
            subscriptionId={subscriptionId}
            onClose={(transferId, state) => {
              finishPack(transferId);
              action.report(state === "failed"
                ? { tone: "error", message: "转存未完成，请查看获取批次。" }
                : { tone: "success", message: state === "succeeded" ? "已入库" : "已收到转存回执" });
            }}
            onDone={refresh}
          />
        </Dialog>
      )}
      {["files", "check-transfer"].includes(params.get("action") || "") && candidateTaskId && (
        (priorFile || (urlAction === "check-transfer" && exactEpisode?.failure?.code !== "transfer_timeout")) ?
          <Dialog title="旧文件记录" onClose={closeCandidates}><PriorFileRecord taskId={candidateTaskId} /></Dialog> :
        <TransferFileDialog
          key={candidateTaskId}
          taskId={candidateTaskId}
          episode={isSeries ? focusEpisode : null}
          coordinate={{subscriptionId,season: isSeries ? Number(focusEpisode?.split("x")[0] ?? 0) : 0, episode: isSeries ? Number(focusEpisode?.split("x")[1] ?? 0) : 0}}
          verify={params.get("action") === "check-transfer"}
          onClose={closeCandidates}
          onDone={refresh}
          onConfirmed={result => {
            const next = new URLSearchParams(params);
            next.delete("action");next.delete("task");next.delete("scan");
            setSearchParams(next, { replace: true, state: { ...returnState, fileReview: result, fileReviewEntry: { subscriptionId, episode: focusEpisode } } });
            action.clearFeedback();
          }}
        />
      )}
      {params.get("action") === "candidates" && candidateTaskId && (
        <Dialog title={candidateDialogTitle(isSeries ? focusEpisode : null)} onClose={closeCandidates}>
          <SubscriptionCandidates
            taskId={candidateTaskId}
            episodeTitle={[detail.data.title, isSeries && focusEpisode].filter(Boolean).join(" · ")}
            onDone={refresh}
            onSelected={() => {
              closeCandidates();
              action.report({ tone: "success", message: "已选择资源" });
            }}
          />
        </Dialog>
      )}
    </>
  );
}

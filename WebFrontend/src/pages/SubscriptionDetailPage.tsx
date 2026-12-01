import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Layers, PackagePlus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { EpisodeIdentityMapping } from "../components/EpisodeIdentityPanel";
import { MediaOverview } from "../components/MediaOverview";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, type HeaderAction, Loading, OffsetPager, PageHeader, Status, useConfirm } from "../components/UI";
import { useActionFeedback, useVisiblePollInterval } from "../hooks";
import type { components } from "../generated/api";
import type { EpisodeMappingOverview, EpisodeWorkView, SubscriptionDetail, SubscriptionEpisode } from "../types";
import { dateTimeLabel, episodeStatusLabel } from "../uiLabels";
import { EpisodeMappingDialog, mappingSummary, probeRunning } from "./mappingParts";
import { PackFillDialog } from "./packParts";
import { listUrl } from "./detailNav";
import { subscriptionPresentation } from "./subscriptionParts";
import { EpisodeCard, EpisodeSection, episodeBucket, LIBRARY_STATES } from "./subscription/EpisodeGrid";
import { candidateDialogTitle, filesDialogTitle, SubscriptionCandidates, TransferFilePicker } from "./subscription/TransferFilePicker";

export { episodeBucket };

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
  const { state: returnState } = useLocation();
  const setParams: typeof setSearchParams = (next, options) => setSearchParams(next, { ...options, state: returnState });
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const visiblePoll = useVisiblePollInterval(3000);
  const candidateTaskId = params.get("task");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyOffset, setHistoryOffset] = useState(0);
  const focusEpisode = params.get("episode");
  const back = (
    <DetailBackLink to={listUrl("/subscriptions", params)}>
      {params.get("discover") === "1" ? "返回搜索结果" : "返回我的订阅"}
    </DetailBackLink>
  );
  const detail = useQuery({
    queryKey: ["subscription", subscriptionId],
    queryFn: ({ signal }) => api<SubscriptionDetail>(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}`, { signal }),
    enabled: Boolean(subscriptionId),
  });
  const history = useQuery({
    queryKey: ["subscription-history", subscriptionId, historyOffset],
    enabled: Boolean(subscriptionId) && historyOpen,
    queryFn: ({ signal }) => api<components["schemas"]["SubscriptionHistory"]>(
      `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/history?offset=${historyOffset}`,
      { signal },
    ),
  });
  const episodeWork = useQuery({
    queryKey: ["episode-work", detail.data?.tmdbId],
    queryFn: () => api<EpisodeWorkView>(`/api/v1/episode-identities/${detail.data!.tmdbId}`),
    enabled: detail.data?.kind === "tv" && (settingsOpen || params.get("action") === "mapping"),
  });
  const mapping = useQuery({
    queryKey: ["season-aliases", subscriptionId],
    queryFn: ({ signal }) => api<EpisodeMappingOverview>(
      `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/season-aliases`,
      { signal },
    ),
    enabled: Boolean(subscriptionId) && detail.data?.kind === "tv" && episodeWork.isFetched && !episodeWork.data?.executionSupported && (settingsOpen || params.get("action") === "mapping"),
    refetchInterval: (query) => (
      probeRunning(query.state.data as EpisodeMappingOverview | undefined) ? visiblePoll : false
    ),
  });
  const mappingAction = useActionFeedback();
  const grid = useRef<HTMLDivElement | null>(null);
  const scrolledTo = useRef<string | null>(null);
  const episodesLoaded = Boolean(detail.data);
  useEffect(() => {
    if (!focusEpisode || !episodesLoaded) return;
    if (scrolledTo.current === focusEpisode) return;
    const card = grid.current?.querySelector(`[data-episode="${CSS.escape(focusEpisode)}"]`);
    if (!card) return;
    scrolledTo.current = focusEpisode;
    card.scrollIntoView({ block: "center", behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }, [focusEpisode, episodesLoaded]);
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["subscriptions"] }),
      client.invalidateQueries({ queryKey: ["subscription", subscriptionId], exact: true }),
      client.invalidateQueries({ queryKey: ["subscription-history", subscriptionId] }),
      client.invalidateQueries({ queryKey: ["jobs"], refetchType: "none" }),
      client.invalidateQueries({ queryKey: ["job-summary"], refetchType: "none" }),
      client.invalidateQueries({ queryKey: ["dashboard"], refetchType: "none" }),
      ...(candidateTaskId ? [client.invalidateQueries({ queryKey: ["job", `media:${candidateTaskId}`], exact: true })] : []),
    ]);
  };

  const closeCandidates = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("task");
    next.delete("scan");
    next.delete("action");
    return next;
  }, { replace: true });

  const openPack = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.set("action", "pack");
    return next;
  });

  const finishPack = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("action");
    next.delete("scan");
    return next;
  }, { replace: true });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>订阅不存在或已被清理</Empty></>;

  const archived = Boolean(detail.data.archivedAt);
  const active = !archived && detail.data.enabled !== false && detail.data.enabled !== 0;
  const canEdit = !archived;
  const inventoryAvailable = detail.data.inventoryState !== "unavailable";
  const updateSubscription = async (changes: { enabled?: boolean; season?: number; wholeSeries?: boolean; startEpisode?: number }) => {
    await api(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}`, { method: "PUT", body: JSON.stringify(changes) });
    await refresh();
  };
  const { badge, upcomingRelease } = subscriptionPresentation(detail.data);
  const { season, startEpisode } = detail.data;
  const isSeries = (detail.data.kind || "tv") === "tv";
  const mappingLine = mappingSummary(mapping.data);
  const waitingResource = (detail.data.episodes || []).filter(
    (episode) => episode.status === "waiting_resource",
  ).length;
  const airedEpisodes = (detail.data.episodes || []).filter(
    (episode) => (season == null || episode.season === season)
      && episode.episode >= (startEpisode || 1)
      && episode.aired !== false && episode.status !== "not_aired",
  );
  const importedEpisodes = detail.data.presentCount ?? airedEpisodes.filter((episode) => LIBRARY_STATES.has(episode.status)).length;
  const expectedEpisodes = detail.data.expectedCount ?? airedEpisodes.length;
  const missingEpisodes = detail.data.missingCount ?? Math.max(0, expectedEpisodes - importedEpisodes);
  const subscriptionRange = isSeries
    ? [season == null ? "整剧" : `第 ${season} 季`, `从第 ${detail.data.startEpisode || 1} 集开始`].join(" · ")
    : (upcomingRelease || detail.data.releaseDate || "电影");
  const attentionCount = (detail.data.episodes || []).filter(
    (episode) => episodeBucket(episode) === "attention",
  ).length;
  const bucket = params.get("ep")
    || (attentionCount > 0 && !focusEpisode ? "attention" : "all");
  const actions: HeaderAction[] = [
    ...(active ? [{
      key: "reconcile",
      label: "缺集核对",
      icon: <RefreshCw size={16} />,
      hint: "只比这一部：TMDB 上有、库里没有的集排进检索。",
      primary: true,
      disabled: action.busy,
      onSelect: () => void action.run(
        () => post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/reconcile`), "已安排核对",
      ),
    }] : []),
    ...(active ? [{
      key: "prewarm",
      label: "资源刷新",
      icon: <Search size={16} />,
      hint: "只为这一部向 PanSou 查一轮，补充候选资源；不动 115。",
      overflow: true,
      disabled: action.busy,
      onSelect: () => void action.run(async () => {
        const result = await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/prewarm`);
        await refresh();
        return result;
      }, "刷新已开始"),
    }] : []),
    ...(active && waitingResource > 0 ? [{
      key: "pack-fill",
      label: "手动补集",
      icon: <PackagePlus size={16} />,
      hint: `从一个整包分享里挑出还缺的 ${waitingResource} 集。`,
      overflow: true,
      disabled: action.busy,
      onSelect: openPack,
    }] : []),
    ...(isSeries ? [{
      key: "mapping",
      label: "剧集映射",
      icon: <Layers size={16} />,
      hint: "资源里的季号和集号是本订阅哪一集的别名；哪些同族条目的资源不归本订阅。",
      overflow: true,
      onSelect: () => setParams((current) => {
        const next = new URLSearchParams(current);
        next.set("action", "mapping");
        return next;
      }),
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
        message: "清理本订阅历史并重新执行，保留媒体、资源和交付凭据。",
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
        await refresh();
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
          await refresh();
          return result;
        }, "已归档"),
      }),
    }]),
  ];

  const taskActions = {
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
    onSelectSource: (episode: SubscriptionEpisode) => setParams((current) => {
      const next = new URLSearchParams(current);
      if (isSeries) next.set("episode", `${episode.season}x${episode.episode}`);
      next.set("task", episode.taskId!);
      next.set("action", "candidates");
      return next;
    }),
    onConfirmFile: (episode: SubscriptionEpisode) => setParams((current) => {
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
      <PageHeader title={detail.data.title || "订阅详情"} actions={actions} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack">
        <MediaOverview label="订阅概况" title={detail.data.title} poster={detail.data.posterURL}>
          <div className="media-overview-meta">
            {badge && <Status {...badge} />}
            <span>{subscriptionRange}</span>
          </div>
          {typeof detail.data.overview === "string" && detail.data.overview && <p>{detail.data.overview}</p>}
          {isSeries && (
            <dl className="subscription-counts">
              {inventoryAvailable && <><div><dt>已入库</dt><dd>{importedEpisodes} 集</dd></div>
              <div><dt>缺少</dt><dd>{missingEpisodes} 集</dd></div></>}
              <div><dt>已播范围</dt><dd>{expectedEpisodes} 集</dd></div>
            </dl>
          )}
        </MediaOverview>
        {isSeries ? <section className="subscription-episodes">
          <h2>分集状态</h2>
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
        <details className="secondary-details subscription-settings" onToggle={(event) => setSettingsOpen(event.currentTarget.open)}>
          <summary>订阅设置与资源状态</summary>
          {isSeries && canEdit && <form className="subscription-season-fields" key={`${season}:${startEpisode}`} onSubmit={(event) => {
            event.preventDefault();
            const values = new FormData(event.currentTarget);
            const selected = String(values.get("season") || "");
            void action.run(() => updateSubscription({
              ...(selected === "" ? { wholeSeries: true } : { season: Number(selected) }),
              startEpisode: Number(values.get("startEpisode")),
            }), "已保存订阅范围", { commitDraft: true, target: event.currentTarget });
          }}>
            <label>订阅季<input type="number" min="0" name="season" placeholder="整剧" defaultValue={season ?? ""} /></label>
            <label>起始集<input type="number" min="1" name="startEpisode" required defaultValue={startEpisode || 1} /></label>
            <button type="submit" disabled={action.busy}>保存范围</button>
          </form>}
          <dl className="detail-grid">
            <dt>质量偏好</dt><dd>{detail.data.resolution || "不限"} · {detail.data.quality || "不限"}</dd>
            <dt>活动任务</dt><dd>{detail.data.activeTaskCount || 0}</dd>
            <dt>资源刷新</dt><dd>{refreshResultLabel(detail.data.resourceRefresh?.lastResult)}</dd>
            <dt>下次可刷新</dt><dd>{dateTimeLabel(detail.data.resourceRefresh?.nextEligibleAt)}</dd>
            {(mapping.data || episodeWork.data?.executionSupported) && (
              <>
                <dt>剧集映射</dt>
                <dd>
                  {episodeWork.data?.executionSupported ? `主 TMDB ${episodeWork.data.primaryTmdbId || "待确认"} · 统一编号对应` : mappingLine.tone
                    ? <Status value={mappingLine.tone} label={mappingLine.text} />
                    : mappingLine.text}
                </dd>
              </>
            )}
          </dl>
        </details>
        <details className="secondary-details" onToggle={(event) => setHistoryOpen(event.currentTarget.open)}>
          <summary>任务历史</summary>
          {history.isLoading ? <Loading /> : history.error ? <ErrorState error={history.error} /> : history.data && (
            <>
              {history.data.items.length ? <ul>
                {history.data.items.map((task) => <li key={task.id}>
                  {isSeries && `S${String(task.season).padStart(2, "0")}E${String(task.episode).padStart(2, "0")} · `}
                  {episodeStatusLabel(task.state)} · {dateTimeLabel(task.updatedAt)}
                </li>)}
              </ul> : <Empty>暂无任务历史</Empty>}
              <OffsetPager
                label="任务历史分页"
                limit={25}
                offset={historyOffset}
                hasNext={history.data.nextOffset != null}
                onChange={setHistoryOffset}
              />
            </>
          )}
        </details>
      </div>
      {params.get("action") === "mapping" && (
        <Dialog
          title="剧集映射"
          onClose={closeCandidates}
        >
          <EpisodeIdentityMapping tmdbId={detail.data.tmdbId}>
            <button
              disabled={mappingAction.busy || probeRunning(mapping.data)}
              onClick={() => void mappingAction.run(async () => {
                const result = await post(
                  `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/season-aliases/probe`,
                );
                await mapping.refetch();
                return result;
              }, "探测已开始")}
            >
              {probeRunning(mapping.data) ? "正在探测" : "重新探测"}
            </button>
          {mapping.isLoading ? <Loading /> : mapping.error ? (
            <ErrorState error={mapping.error} />
          ) : (
            <EpisodeMappingDialog
              subscriptionId={subscriptionId}
              tmdbId={detail.data.tmdbId}
              title={detail.data.title}
              posterURL={detail.data.posterURL}
              firstAirDate={detail.data.firstAirDate}
              data={mapping.data}
              action={mappingAction}
              onChanged={async () => {
                await mapping.refetch();
                await refresh();
              }}
            />
          )}
          </EpisodeIdentityMapping>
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
            onClose={() => {
              finishPack();
              action.report({ tone: "success", message: "已排队转存" });
            }}
            onDone={refresh}
          />
        </Dialog>
      )}
      {["files", "check-transfer"].includes(params.get("action") || "") && candidateTaskId && (
        <Dialog title={params.get("action") === "check-transfer" ? "核对原下载目录" : filesDialogTitle(isSeries ? focusEpisode : null)} onClose={closeCandidates}>
          <TransferFilePicker
            taskId={candidateTaskId}
            verify={params.get("action") === "check-transfer"}
            onDone={refresh}
            onConfirmed={(result) => {
              closeCandidates();
              const message = result === "adopted" ? "已核验并收编"
                : result === "replaced" ? "已排队重新找源" : "文件已确认，整理中";
              action.report({ tone: "success", message });
            }}
          />
        </Dialog>
      )}
      {params.get("action") === "candidates" && candidateTaskId && (
        <Dialog title={candidateDialogTitle(isSeries ? focusEpisode : null)} onClose={closeCandidates}>
          <SubscriptionCandidates
            taskId={candidateTaskId}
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

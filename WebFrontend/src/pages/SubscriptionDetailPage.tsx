import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Layers, PackagePlus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { type RefObject, useEffect, useRef, useState } from "react";
import { useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { MediaOverview } from "../components/MediaOverview";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, FilterBar, type HeaderAction, Loading, PageActions, PageHeader, SegmentedFilter, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { components } from "../generated/api";
import type { EpisodeMappingOverview, SubscriptionDetail, SubscriptionEpisode, TaskCandidate } from "../types";
import { dateTimeLabel, episodeAliasLabel, episodeStatusLabel, fileSizeLabel, pipelineStageLabel } from "../uiLabels";
import { CandidateCard } from "./candidateParts";
import { EpisodeMappingDialog, mappingSummary, probeRunning } from "./mappingParts";
import { PackFillDialog } from "./packParts";
import { listUrl } from "./detailNav";
import { subscriptionPresentation } from "./subscriptionParts";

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
  const [params, setSearchParams] = useSearchParams();
  const { state: returnState } = useLocation();
  const setParams: typeof setSearchParams = (next, options) => setSearchParams(next, { ...options, state: returnState });
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const candidateTaskId = params.get("task");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyOffset, setHistoryOffset] = useState(0);
  // Task links carry the episode they are about ("2x6").  Without this the
  // parameter would ride along unused and the user has to find the episode by
  // hand in a grid that can hold a whole season.
  const focusEpisode = params.get("episode");
  // 同一条订阅可以从我的订阅进来，也可以从 TMDB 搜索结果里点进来；返回链接说的
  // 是回到刚才那一屏，所以按地址里还在不在发现模式决定怎么称呼它。
  const back = (
    <DetailBackLink to={listUrl("/subscriptions", params)}>
      {params.get("discover") === "1" ? "返回搜索结果" : "返回我的订阅"}
    </DetailBackLink>
  );
  const detail = useQuery({
    queryKey: ["subscription", subscriptionId],
    queryFn: () => api<SubscriptionDetail>(`/api/v1/subscriptions/${subscriptionId}`),
    enabled: Boolean(subscriptionId),
  });
  const history = useQuery({
    queryKey: ["subscription-history", subscriptionId, historyOffset],
    enabled: Boolean(subscriptionId) && historyOpen,
    queryFn: () => api<components["schemas"]["SubscriptionHistory"]>(
      `/api/v1/subscriptions/${subscriptionId}/history?offset=${historyOffset}`,
    ),
  });
  // 对照和同族名单是同一件事的两半，所以是一个读模型、一个请求：探测跑起来时
  // 要轮询，两个 query 各自轮询会互相打架。电影没有季号，这一整块都不出现。
  const mapping = useQuery({
    queryKey: ["season-aliases", subscriptionId],
    queryFn: () => api<EpisodeMappingOverview>(
      `/api/v1/subscriptions/${subscriptionId}/season-aliases`,
    ),
    enabled: Boolean(subscriptionId) && detail.data?.kind === "tv" && (settingsOpen || params.get("action") === "mapping"),
    refetchInterval: (query) => (
      probeRunning(query.state.data as EpisodeMappingOverview | undefined) ? 3000 : false
    ),
  });
  const mappingAction = useActionFeedback();
  const grid = useRef<HTMLDivElement | null>(null);
  const actionSection = useRef<HTMLElement>(null);
  const scrolledTo = useRef<string | null>(null);
  const episodesLoaded = Boolean(detail.data);
  useEffect(() => {
    if (!focusEpisode || !episodesLoaded) return;
    // Scroll only when the target changes, so clicking 选源 on the focused
    // episode does not yank the page while the candidate list opens below.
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

  // Leaves the episode in place, so the grid keeps the card highlighted after
  // the dialog closes, and replaces the entry so 后退 does not reopen it.
  const closeCandidates = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("task");
    next.delete("action");
    return next;
  }, { replace: true });

  // 不碰 scan：上一次扫描还挂在地址里的话，重新打开就接着看那一次的结果。
  const openPack = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.set("action", "pack");
    return next;
  });

  // 转存成功才把 scan 丢掉——那次扫描的结果已经用掉了。关窗口不算用掉，所以
  // closeCandidates 不动它。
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
    await api(`/api/v1/subscriptions/${subscriptionId}`, { method: "PUT", body: JSON.stringify(changes) });
    await refresh();
  };
  const { badge, upcomingRelease } = subscriptionPresentation(detail.data);
  const { season, startEpisode } = detail.data;
  // 电影没有季号，也就没有映射可言。
  const isSeries = (detail.data.kind || "tv") === "tv";
  const mappingLine = mappingSummary(mapping.data);
  // 手动补集只对「等待资源」有意义：再往后的集已经有自己的来源和转存了。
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
  // 有需要处理的就默认落在那一档：排查「E275 到 E284 为什么失败」应该是一次点击，
  // 不是从头滚十五屏。带着分集参数进来的除外——那条链接指名要看某一集，不能被
  // 筛掉。选中的档位走地址，前进后退能回到当时那一屏。
  const attentionCount = (detail.data.episodes || []).filter(
    (episode) => episodeBucket(episode) === "attention",
  ).length;
  const bucket = params.get("ep")
    || (attentionCount > 0 && !focusEpisode ? "attention" : "all");
  const actions: HeaderAction[] = [
    // 主操作只留一个。上一版把四个内部术语平铺在标题旁，手机上换行成两行、约
    // 140px，正文全被压到折叠线以下；而「重新执行订阅」和「立即核对」的区别、
    // 「强制预热资源」打的是 115 还是 PanSou，页面上一个字也没写。
    ...(active ? [{
      key: "reconcile",
      label: "缺集核对",
      icon: <RefreshCw size={16} />,
      hint: "只比这一部：TMDB 上有、库里没有的集排进检索。",
      primary: true,
      disabled: action.busy,
      onSelect: () => void action.run(
        () => post(`/api/v1/subscriptions/${subscriptionId}/reconcile`), "已安排核对",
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
        const result = await post(`/api/v1/subscriptions/${subscriptionId}/prewarm`);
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
          const result = await post(`/api/v1/subscriptions/${subscriptionId}/restart`);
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
        const result = await post(`/api/v1/subscriptions/${subscriptionId}/restore`);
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
          const result = await api(`/api/v1/subscriptions/${subscriptionId}`, { method: "DELETE" });
          await refresh();
          return result;
        }, "已归档"),
      }),
    }]),
  ];

  const taskActions = {
    onRetry: (taskId: string) => void action.run(async () => {
      const result = await post(`/api/v1/tasks/${taskId}/retry`);
      await refresh();
      return result;
    }, "已重新进入队列"),
    onCancel: (taskId: string) => void action.run(async () => {
      const result = await post(`/api/v1/tasks/${taskId}/cancel`);
      await refresh();
      return result;
    }, "已取消本次任务"),
    onResearch: (taskId: string) => void action.run(async () => {
      const result = await post<{ candidateCount: number }>(`/api/v1/tasks/${taskId}/candidates/refresh`);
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
      <PageHeader title={detail.data.title || "订阅详情"} extra={
        <a className="button-link" href="#subscription-actions" onClick={(event) => {
          event.preventDefault();
          actionSection.current?.scrollIntoView({ block: "start" });
          actionSection.current?.focus({ preventScroll: true });
        }}>订阅操作</a>
      } />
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
        <section ref={actionSection} className="subscription-actions" id="subscription-actions" aria-labelledby="subscription-actions-heading" tabIndex={-1}>
          <h2 id="subscription-actions-heading">订阅操作</h2>
          <PageActions actions={actions} />
        </section>
        <details className="secondary-details subscription-settings" onToggle={(event) => setSettingsOpen(event.currentTarget.open)}>
          <summary>订阅设置与资源状态</summary>
          {isSeries && canEdit && <form className="subscription-season-fields" key={`${season}:${startEpisode}`} onSubmit={(event) => {
            event.preventDefault();
            const values = new FormData(event.currentTarget);
            const selected = String(values.get("season") || "");
            void action.run(() => updateSubscription({
              ...(selected === "" ? { wholeSeries: true } : { season: Number(selected) }),
              startEpisode: Number(values.get("startEpisode")),
            }), "已保存订阅范围");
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
            {mapping.data && (
              <>
                <dt>剧集映射</dt>
                <dd>
                  {mappingLine.tone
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
              <div className="button-row">
                {historyOffset > 0 && <button onClick={() => setHistoryOffset(Math.max(0, historyOffset - 25))}>上一页</button>}
                {history.data.nextOffset != null && <button onClick={() => setHistoryOffset(history.data.nextOffset!)}>下一页</button>}
              </div>
            </>
          )}
        </details>
      </div>
      {params.get("action") === "mapping" && (
        <Dialog
          title="剧集映射"
          actions={
            // 这是这个功能唯一的启动方式：自动排队隔一天才肯再探一次，手动这条
            // 不受节流。排进去之后 refetchInterval 自己会盯着，不用人再点一次。
            <button
              disabled={mappingAction.busy || probeRunning(mapping.data)}
              onClick={() => void mappingAction.run(async () => {
                const result = await post(
                  `/api/v1/subscriptions/${subscriptionId}/season-aliases/probe`,
                );
                await mapping.refetch();
                return result;
              }, "探测已开始")}
            >
              {probeRunning(mapping.data) ? "正在探测" : "重新探测"}
            </button>
          }
          onClose={closeCandidates}
        >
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
        </Dialog>
      )}
      {params.get("action") === "pack" && (
        <Dialog
          title={`手动补集 · 还缺 ${waitingResource} 集`}
          // 第一屏只有一件事要做：把链接贴进去。接着上一次扫描打开时这个框不
          // 存在，选择器匹配不到，焦点交回浏览器。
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
            onConfirmed={(adopted) => {
              closeCandidates();
              action.report({ tone: "success", message: adopted ? "已核验并收编" : "文件已确认，整理中" });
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

const EPISODE_BUCKETS: Array<[value: string, label: string]> = [
  ["all", "全部"], ["attention", "需要处理"], ["running", "进行中"],
  ["library", "已入库"], ["pending", "未入库"],
];

const BUCKET_EMPTY: Record<string, string> = {
  attention: "这一部没有等着人动手的分集",
  running: "没有正在跑的分集",
  library: "还没有入库的分集",
  pending: "没有还没安排的分集",
};

const LIBRARY_STATES = new Set(["completed", "adopted"]);
// 有按钮可按的都算「需要处理」，这一档存在的理由就是它。失败要人来重试，待选源
// 要人来挑，等待资源是资源库里压根没有——将夜就在这一档上卡了一个多月。
const ATTENTION_STATES = new Set(["failed", "awaiting_selection", "waiting_resource", "waiting_user"]);
const IDLE_STATES = new Set(["not_aired", "air_date_unknown", "not_in_library", "cancelled"]);

export function episodeBucket(episode: SubscriptionEpisode): string {
  if (LIBRARY_STATES.has(episode.status)) return "library";
  if (ATTENTION_STATES.has(episode.status)
    || episode.canRetry || episode.canSelectCandidate || episode.canResearch) return "attention";
  if (IDLE_STATES.has(episode.status) || !episode.taskId) return "pending";
  return "running";
}

/**
 * 分集网格。上一版是一次性铺开的全量列表：《将夜》30 集在 iPhone 上就有 5829px，
 * 《完美世界》284 集按同样密度约 5.5 万 px，中间没有任何筛选或折叠。现在先按状态
 * 分档，再按季分节；卡片本身交给 content-visibility，屏幕外的不参与排版与绘制。
 */
function EpisodeSection({
  episodes, bucket, onBucket, focusEpisode, gridRef, busy,
  onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
}: {
  episodes: SubscriptionEpisode[];
  bucket: string;
  onBucket: (value: string) => void;
  focusEpisode: string | null;
  gridRef: RefObject<HTMLDivElement | null>;
  busy: boolean;
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResearch: (taskId: string) => void;
  onSelectSource: (episode: SubscriptionEpisode) => void;
  onConfirmFile: (episode: SubscriptionEpisode) => void;
}) {
  const visible = bucket === "all"
    ? episodes
    : episodes.filter((episode) => episodeBucket(episode) === bucket);
  const seasons = [...new Set(visible.map((episode) => Number(episode.season)))].sort((a, b) => a - b);
  const focusSeason = Number((focusEpisode || "").split("x")[0]);
  // 折叠只在真有多季时才有意义。默认摊开需要动手的那几季，其次是链接指名的那一
  // 季；都没有就摊开第一季，而不是给人一屏全是折叠条。
  const opened = new Set(seasons.filter((season) => visible.some(
    (episode) => Number(episode.season) === season && episodeBucket(episode) === "attention",
  )));
  if (focusSeason) opened.add(focusSeason);
  if (!opened.size && seasons.length) opened.add(seasons[0]);

  const grid = (rows: SubscriptionEpisode[]) => (
    <div className="episode-grid">
      {rows.map((episode) => (
        <EpisodeCard
          key={`${episode.season}-${episode.episode}`}
          episode={episode}
          focused={focusEpisode === `${episode.season}x${episode.episode}`}
          busy={busy}
          onRetry={onRetry}
          onCancel={onCancel}
          onResearch={onResearch}
          onSelectSource={onSelectSource}
          onConfirmFile={onConfirmFile}
        />
      ))}
    </div>
  );

  return (
    <>
      <FilterBar>
        <SegmentedFilter label="分集筛选" value={bucket} options={EPISODE_BUCKETS} onChange={onBucket} />
      </FilterBar>
      <div ref={gridRef}>
        {!visible.length ? (
          <Empty hint="可切换筛选或查看全部。">
            {BUCKET_EMPTY[bucket] || "还没有分集记录"}
          </Empty>
        ) : seasons.length < 2 ? grid(visible) : seasons.map((season) => {
          const rows = visible.filter((episode) => Number(episode.season) === season);
          const attention = rows.filter((episode) => episodeBucket(episode) === "attention").length;
          return (
            <details className="episode-season" key={season} open={opened.has(season)}>
              <summary>
                <strong>第 {season} 季</strong>
                <span className="disclosure-meta">{rows.length} 集{attention ? ` · 需处理 ${attention}` : ""}</span>
              </summary>
              {grid(rows)}
            </details>
          );
        })}
      </div>
    </>
  );
}

function EpisodeCard({
  episode, focused, busy, movie = false, onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
}: {
  episode: SubscriptionEpisode;
  focused: boolean;
  movie?: boolean;
  busy: boolean;
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResearch: (taskId: string) => void;
  onSelectSource: (episode: SubscriptionEpisode) => void;
  onConfirmFile: (episode: SubscriptionEpisode) => void;
}) {
  const taskId = episode.taskId;
  const canCheckTransfer = episode.status === "failed" && episode.failure?.code === "transfer_timeout";
  const aliasLabel = episodeAliasLabel(episode.aliases);
  return (
    <div
      className={`episode${focused ? " is-focused" : ""}`}
      data-episode={`${episode.season}x${episode.episode}`}
    >
      <div className="episode-head">
        {!movie && <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>}
        {(episode.inventoryState !== "unknown" || episode.taskId || episode.airState !== "due")
          && <Status value={episode.status} label={episodeStatusLabel(episode.status)} />}
      </div>
      {/* 这部剧的资源全按发布组的季号命名，为什么某个包能对上，只看 S01E155
          是看不出来的。有对照才写这一行，没有就什么都不加。 */}
      {aliasLabel && <p className="episode-alias">{aliasLabel}</p>}
      {!movie && episode.airDate && <p className="episode-alias">计划播出：{episode.airDate}</p>}
      {episode.functionLabel && <p>{episode.functionLabel}{episode.failureStage ? ` · ${pipelineStageLabel(episode.failureStage)}` : ""}</p>}
      {episode.failure?.message && <EpisodeFailure message={episode.failure.message} />}
      {/* 没有任务就没有可按的东西：这四个按钮全都要拿 taskId 去发请求。 */}
      {taskId && (episode.canRetry || episode.canCancel || episode.canSelectCandidate || episode.canResearch || episode.canConfirmFile || canCheckTransfer) && (
        <div className="episode-actions">
          {episode.canSelectCandidate && <button className="primary" onClick={() => onSelectSource(episode)}>选源</button>}
          {/* 指认排在重试前面：转存已经把包收回来了，看一眼文件名往往当场就能
              定夺，比换个源重收一遍快得多。 */}
          {episode.canConfirmFile && <button className="primary" onClick={() => onConfirmFile(episode)}>指认文件</button>}
          {canCheckTransfer && <button onClick={() => onConfirmFile(episode)}>核对原文件</button>}
          {episode.canRetry && <button disabled={busy} onClick={() => onRetry(taskId)}>重试</button>}
          {episode.canCancel && <button disabled={busy} onClick={() => onCancel(taskId)}>取消本次任务</button>}
          {episode.canResearch && <button disabled={busy} onClick={() => onResearch(taskId)}>重新匹配</button>}
        </div>
      )}
    </div>
  );
}

// 一条失败说明能有一百来字，铺在卡面上就是正常卡片的三倍高，一屏里再也看不见
// 别的集。卡面只留第一句，全文收进展开层。
const FAILURE_SUMMARY = 30;

function EpisodeFailure({ message }: { message: string }) {
  const text = message.trim();
  if (text.length <= FAILURE_SUMMARY) return <p className="form-error">{text}</p>;
  const firstLine = text.split("\n", 1)[0];
  const sentenceEnd = firstLine.search(/[。！？；]/);
  const completeSentence = sentenceEnd >= 0 && sentenceEnd < FAILURE_SUMMARY;
  const prefix = firstLine.slice(0, completeSentence ? sentenceEnd + 1 : FAILURE_SUMMARY);
  return (
    <details className="episode-failure">
      <summary className="form-error">
        <span>{prefix}{!completeSentence && prefix.length < firstLine.length && <span className="failure-ellipsis">…</span>}</span>
      </summary>
      <p className="form-error">{text.slice(prefix.length)}</p>
    </details>
  );
}

// The episode arrives as the "1x185" the grid uses for its anchors.
function candidateDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "选择资源";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 选择资源`;
}

function filesDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "指认转存回来的文件";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 指认文件`;
}

/**
 * 自动比对说「一个文件也对不上」之后，这里是唯一的放行口。
 *
 * 列的是这次转存自己记下的清单，所以指认改不了「115 给了我们什么」，只能在
 * 其中挑一个。挑中之后按这一集的季集重命名入库——发布组把文件叫 S03E01，落进
 * 媒体库仍然是这一集自己的编号。
 */
function TransferFilePicker({
  taskId,
  onDone,
  onConfirmed,
  verify = false,
}: {
  taskId: string;
  verify?: boolean;
  onDone: () => Promise<void>;
  onConfirmed: (adopted?: boolean) => void;
}) {
  const files = useQuery({
    queryKey: ["transfer-files", taskId, verify],
    queryFn: () => api<components["schemas"]["TransferFilePage"]>(`/api/v1/tasks/${taskId}/transfer-files${verify ? "?verify=true" : ""}`),
    refetchOnWindowFocus: false,
    retry: false,
  });
  const action = useActionFeedback();
  if (files.isLoading) return <Loading />;
  if (files.error) return <ErrorState error={files.error} />;
  const rows = files.data?.files || [];
  const recovery = files.data?.recovery;
  if (verify) {
    const remote = files.data?.remoteCheck;
    return <section>
      <p>{remote?.reason || recovery?.reason || "暂未取得原目录核对结果"}</p>
      {remote && <p>已核对 {remote.directoryCount} 个目录、{remote.fileCount} 个文件。</p>}
      {remote?.matchedFileName && <p>候选文件：{remote.matchedFileName}</p>}
      <p>本次仅核对原目录，不会重新提交转存。</p>
    </section>;
  }
  if (recovery?.status === "adopt_existing") {
    return <section>
      <p>{recovery.reason}</p>
      <button className="primary" disabled={action.busy} onClick={() => void (async () => {
        const outcome = await action.run(async () => {
          await post(`/api/v1/tasks/${taskId}/adopt-existing`, {
            fileId: recovery.suggestedFileId, taskVersion: recovery.taskVersion,
            transferVersion: recovery.transferVersion, assetId: recovery.localAssetId,
            assetVersionId: recovery.localAssetVersionId,
          });
          await onDone();
          return true;
        });
        if (outcome) onConfirmed(true);
      })()}>核验并收编已有文件</button>
      <ActionNotice feedback={action.feedback} />
    </section>;
  }
  if (!rows.length) {
    return <Empty hint={recovery?.reason || "请核对原结果或换源。"}>未收到视频文件</Empty>;
  }
  return (
    <section className="candidate-section">
      <p>指认后按这一集的季集重命名入库，原文件名不参与命名。</p>
      {recovery && <p>{recovery.reason}</p>}
      {rows.map((file) => (
        <article className="candidate" key={file.fileId}>
          <div>
            <strong>{file.name}</strong>
            {recovery?.suggestedFileId === file.fileId && <p>与本集匹配</p>}
            <p>{fileSizeLabel(file.size)}</p>
          </div>
          <button
            className="primary"
            disabled={action.busy || (recovery != null && !["ready", "choose_file"].includes(recovery.status))}
            onClick={() => void (async () => {
              // 成功提示会随对话框一起消失，所以这里只报失败；成功由页面来说。
              const outcome = await action.run(async () => {
                await post(`/api/v1/tasks/${taskId}/confirm-file`, {
                  fileId: file.fileId, taskVersion: recovery?.taskVersion,
                  transferVersion: recovery?.transferVersion ?? undefined,
                });
                await onDone();
                return true;
              });
              if (outcome) onConfirmed();
            })()}
          >
            就是这个
          </button>
        </article>
      ))}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

function SubscriptionCandidates({
  taskId,
  onDone,
  onSelected,
}: {
  taskId: string;
  onDone: () => Promise<void>;
  onSelected: () => void;
}) {
  const candidates = useQuery({
    queryKey: ["candidates", taskId],
    queryFn: () => api<TaskCandidate[]>(`/api/v1/tasks/${taskId}/candidates`),
  });
  const action = useActionFeedback();
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const hasCheckable = (candidates.data || []).some((item) => item.linkCheckApplicable !== false && item.transferType !== "ed2k" && item.transferType !== "magnet");
  return (
    <section className="candidate-section">
      <div className="candidate-tools">
        {/* Refreshing is what an empty list needs most, so it stays regardless
            of whether there is anything here to check. */}
        <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/refresh`); await candidates.refetch(); await onDone(); return result; }, "候选已刷新")}><RefreshCw size={15} />从资源库刷新</button>
        {hasCheckable && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/check`); await candidates.refetch(); return result; }, "检测已提交")}>检测链接有效性</button>}
      </div>
      {!candidates.data?.length ? <Empty hint="可重新检索或添加来源。">暂无候选资源</Empty> : candidates.data.map((item) => (
        <CandidateCard
          key={item.id}
          item={item}
          busy={action.busy}
          onSelect={() => void (async () => {
            // A success message would go down with the dialog, so only failures
            // are reported here; the page raises the success notice itself.
            const outcome = await action.run(async () => {
              await post(`/api/v1/tasks/${taskId}/select-candidate`, {
                candidateId: item.id,
                force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState || ""),
              });
              await onDone();
              return true;
            });
            if (outcome) onSelected();
          })()}
        />
      ))}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

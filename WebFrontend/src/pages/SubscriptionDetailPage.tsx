import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, PackagePlus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { type RefObject, useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, FilterBar, type HeaderAction, Loading, PageHeader, SegmentedFilter, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { SeasonAlias, SubscriptionDetail, SubscriptionEpisode, TmdbSibling, TransferFile } from "../types";
import { dateTimeLabel, episodeStatusLabel, fileSizeLabel, pipelineStageLabel } from "../uiLabels";
import { CandidateCard } from "./candidateParts";
import { PackFillDialog } from "./packParts";
import { listUrl } from "./detailNav";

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
  const [params, setParams] = useSearchParams();
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const candidateTaskId = params.get("task");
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
  const grid = useRef<HTMLDivElement | null>(null);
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
    card.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [focusEpisode, episodesLoaded]);
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["subscriptions"] }),
      client.invalidateQueries({ queryKey: ["subscription"] }),
      // Subscription actions can create, remove, or reset pipeline history.
      // Invalidate every task-center read model so navigating to it never
      // shows the pre-action task list from the query cache.
      // Refetch inactive task-center queries as well.  The user usually
      // starts a restart from this page and then opens the task center;
      // invalidating only active queries leaves its cached list stale until
      // the next polling tick.
      client.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
      client.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      client.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
      client.invalidateQueries({ queryKey: ["dashboard"], refetchType: "all" }),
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
  // 手动补集只对「等待资源」有意义：再往后的集已经有自己的来源和转存了。
  const waitingResource = (detail.data.episodes || []).filter(
    (episode) => episode.status === "waiting_resource",
  ).length;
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
    {
      key: "reconcile",
      label: "缺集核对",
      icon: <RefreshCw size={16} />,
      hint: "只比这一部：TMDB 上有、库里没有的集排进检索。",
      primary: true,
      disabled: action.busy,
      onSelect: () => void action.run(async () => {
        const result = await post(`/api/v1/subscriptions/${subscriptionId}/reconcile`);
        await refresh();
        return result;
      }, "核对已开始"),
    },
    ...(!archived ? [{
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
    ...(!archived && waitingResource > 0 ? [{
      key: "pack-fill",
      label: "手动补集",
      icon: <PackagePlus size={16} />,
      hint: `从一个整包分享里挑出还缺的 ${waitingResource} 集。`,
      overflow: true,
      disabled: action.busy,
      onSelect: openPack,
    }] : []),
    ...(!archived && detail.data.enabled ? [{
      key: "restart",
      label: "重跑整条订阅",
      icon: <RotateCcw size={16} />,
      hint: "清掉这一部的历史任务重来一遍，其他订阅不受影响。",
      overflow: true,
      disabled: action.busy,
      onSelect: () => confirmation.ask({
        title: "重跑整条订阅",
        message: "将清除当前订阅的历史任务和记录，再同步 Emby 并刷新资源；不影响其他订阅、媒体库和资源库。",
        confirmLabel: "重跑",
        onConfirm: () => void action.run(async () => {
          const result = await post(`/api/v1/subscriptions/${subscriptionId}/restart`);
          await refresh();
          return result;
        }, "订阅流程已开始"),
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
        message: "归档将停止新任务，历史保留。",
        confirmLabel: "归档",
        onConfirm: () => void action.run(async () => {
          const result = await api(`/api/v1/subscriptions/${subscriptionId}`, { method: "DELETE" });
          await refresh();
          return result;
        }, "已归档"),
      }),
    }]),
  ];

  return (
    <>
      {back}
      <PageHeader title={detail.data.title || "订阅详情"} actions={actions} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack">
        <dl className="detail-grid">
          <dt>订阅状态</dt><dd>{detail.data.enabled ? "追更中" : "已暂停"}</dd>
          <dt>质量偏好</dt><dd>{detail.data.resolution || "不限"} · {detail.data.quality || "不限"}</dd>
          <dt>起始集数</dt><dd>{detail.data.startEpisode || 1}</dd>
          <dt>任务</dt><dd>{detail.data.activeTaskCount || 0}</dd>
          <dt>资源刷新</dt><dd>{refreshResultLabel(detail.data.resourceRefresh?.lastResult)}</dd>
          <dt>下次可刷新</dt><dd>{dateTimeLabel(detail.data.resourceRefresh?.nextEligibleAt)}</dd>
        </dl>
        <SeasonAliasSection subscriptionId={subscriptionId} onApplied={refresh} />
        <h3>分集状态</h3>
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
          onRetry={(taskId) => void action.run(async () => {
            const result = await post(`/api/v1/tasks/${taskId}/retry`);
            await refresh();
            return result;
          }, "已重新进入队列")}
          onCancel={(taskId) => void action.run(async () => {
            const result = await post(`/api/v1/tasks/${taskId}/cancel`);
            await refresh();
            return result;
          }, "已请求取消")}
          onResearch={(taskId) => void action.run(async () => {
            const result = await post<{ candidateCount: number }>(`/api/v1/tasks/${taskId}/candidates/refresh`);
            await refresh();
            return result;
          }, (result) => result?.candidateCount
            ? `已匹配到 ${result.candidateCount} 条候选，可以选源了`
            : "资源库里仍没有覆盖这一集的资源")}
          onSelectSource={(episode) => setParams((current) => {
            const next = new URLSearchParams(current);
            next.set("episode", `${episode.season}x${episode.episode}`);
            next.set("task", episode.taskId!);
            next.set("action", "candidates");
            return next;
          })}
          onConfirmFile={(episode) => setParams((current) => {
            const next = new URLSearchParams(current);
            next.set("episode", `${episode.season}x${episode.episode}`);
            next.set("task", episode.taskId!);
            next.set("action", "files");
            return next;
          })}
        />
      </div>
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
              action.report({ tone: "success", message: "已排入转存，进度在任务中心" });
            }}
            onDone={refresh}
          />
        </Dialog>
      )}
      {params.get("action") === "files" && candidateTaskId && (
        <Dialog title={filesDialogTitle(focusEpisode)} onClose={closeCandidates}>
          <TransferFilePicker
            taskId={candidateTaskId}
            onDone={refresh}
            onConfirmed={() => {
              closeCandidates();
              action.report({ tone: "success", message: "已指认文件，正在整理入库" });
            }}
          />
        </Dialog>
      )}
      {params.get("action") === "candidates" && candidateTaskId && (
        <Dialog title={candidateDialogTitle(focusEpisode)} onClose={closeCandidates}>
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
const IDLE_STATES = new Set(["not_aired", "not_in_library", "cancelled"]);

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
          <Empty hint="换一档看看，或者用「全部」看这一部的完整分集表。">
            {BUCKET_EMPTY[bucket] || "还没有分集记录"}
          </Empty>
        ) : seasons.length < 2 ? grid(visible) : seasons.map((season) => {
          const rows = visible.filter((episode) => Number(episode.season) === season);
          const attention = rows.filter((episode) => episodeBucket(episode) === "attention").length;
          return (
            <details className="episode-season" key={season} open={opened.has(season)}>
              <summary>
                <strong><span aria-hidden="true" /> 第 {season} 季</strong>
                <span>{rows.length} 集{attention ? ` · 需处理 ${attention}` : ""}</span>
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
  episode, focused, busy, onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
}: {
  episode: SubscriptionEpisode;
  focused: boolean;
  busy: boolean;
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResearch: (taskId: string) => void;
  onSelectSource: (episode: SubscriptionEpisode) => void;
  onConfirmFile: (episode: SubscriptionEpisode) => void;
}) {
  const taskId = episode.taskId;
  return (
    <div
      className={`episode${focused ? " is-focused" : ""}`}
      data-episode={`${episode.season}x${episode.episode}`}
    >
      <div className="episode-head">
        <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
        <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
      </div>
      {episode.functionLabel && <p>{episode.functionLabel}{episode.failureStage ? ` · ${pipelineStageLabel(episode.failureStage)}` : ""}</p>}
      {episode.failure?.message && <EpisodeFailure message={episode.failure.message} />}
      {/* 没有任务就没有可按的东西：这四个按钮全都要拿 taskId 去发请求。 */}
      {taskId && (episode.canRetry || episode.canCancel || episode.canSelectCandidate || episode.canResearch || episode.canConfirmFile) && (
        <div className="episode-actions">
          {/* 指认排在重试前面：转存已经把包收回来了，看一眼文件名往往当场就能
              定夺，比换个源重收一遍快得多。 */}
          {episode.canConfirmFile && <button className="primary subtle" onClick={() => onConfirmFile(episode)}>指认文件</button>}
          {episode.canRetry && <button disabled={busy} onClick={() => onRetry(taskId)}>重试</button>}
          {episode.canCancel && <button disabled={busy} onClick={() => onCancel(taskId)}>取消</button>}
          {episode.canSelectCandidate && <button className="primary subtle" onClick={() => onSelectSource(episode)}>选源</button>}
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
  if (message.length <= FAILURE_SUMMARY) return <p className="form-error">{message}</p>;
  const head = message.split("\n")[0];
  const stop = head.search(/[。！？；]/);
  const summary = stop > 0 && stop < FAILURE_SUMMARY ? head.slice(0, stop + 1) : `${head.slice(0, FAILURE_SUMMARY)}…`;
  return (
    <details className="episode-failure">
      <summary className="form-error">{summary}</summary>
      <p className="form-error">{message}</p>
    </details>
  );
}

// The episode arrives as the "1x185" the grid uses for its anchors.
function candidateDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "选择资源";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 选择资源`;
}

/**
 * 发布组的季号和 TMDB 的季号是两套编号，这里把对照摆出来让人过目。
 *
 * 判定是系统做的——偏移由 TMDB 剧集组出候选、发布日期与播出日期对齐挑出来的
 * 那个。什么时候真的改资源库覆盖由人点：应用即放行，等资源的任务下一轮调度
 * 就选得到源。
 */
function SeasonAliasSection({
  subscriptionId,
  onApplied,
}: {
  subscriptionId: string;
  onApplied: () => Promise<void>;
}) {
  const aliases = useQuery({
    queryKey: ["season-aliases", subscriptionId],
    queryFn: () => api<{ aliases: SeasonAlias[] }>(
      `/api/v1/subscriptions/${subscriptionId}/season-aliases`,
    ),
    enabled: Boolean(subscriptionId),
  });
  const siblings = useQuery({
    queryKey: ["tmdb-siblings", subscriptionId],
    queryFn: () => api<{ siblings: TmdbSibling[] }>(
      `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings`,
    ),
    enabled: Boolean(subscriptionId),
  });
  const action = useActionFeedback();
  const rows = aliases.data?.aliases || [];
  const siblingRows = siblings.data?.siblings || [];
  if (!rows.length && !siblingRows.length) return null;
  const act = (alias: SeasonAlias, verb: "apply" | "reject") => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/season-aliases/${alias.publisherSeason}/${verb}`,
    );
    await aliases.refetch();
    await onApplied();
    return result;
  }, verb === "apply" ? "已应用，等资源的任务下一轮就能选到源" : "已标记为错误");
  return (
    <>
      {rows.length > 0 && <h3>发布组季号对照</h3>}
      <section className="candidate-section">
        {rows.map((alias) => (
          <article className="candidate" key={alias.publisherSeason}>
            <div>
              <strong>{alias.summary}</strong>
              {alias.basis && <p>依据：{alias.basis}</p>}
              {alias.sourceTmdbId && (
                <p>
                  这条对照的日期来自同族条目
                  {alias.sourceTitle ? `《${alias.sourceTitle}》` : ""}
                  （TMDB {alias.sourceTmdbId}）；集号仍然记在本订阅的坐标下
                </p>
              )}
              {alias.segments.length > 1 && (
                <p>这一季在 TMDB 上跨了 {alias.segments.length} 季，应用时整季一起生效</p>
              )}
              {alias.matches.length > 0 && (
                <p>
                  {alias.matches.length} 份资源的发布日期与播出日期分别差{" "}
                  {alias.matches.map((match) => `${match.days}`).join(" / ")} 天
                </p>
              )}
              {alias.reason && <p>{alias.reason}</p>}
              <p>
                <Status
                  value={
                    alias.applied ? "ok" : alias.state === "rejected" ? "failed" : "warning"
                  }
                  label={
                    alias.applied
                      ? "已应用到资源库"
                      : alias.state === "rejected"
                        ? "已标记为错误"
                        : alias.state === "active"
                          ? "证据充分，待应用"
                          : "证据不足，待确认"
                  }
                />
              </p>
            </div>
            <div className="candidate-actions">
              {!alias.applied && alias.state !== "rejected" && (
                <button className="primary" disabled={action.busy} onClick={() => act(alias, "apply")}>
                  应用到资源库
                </button>
              )}
              {alias.state !== "rejected" && (
                <button disabled={action.busy} onClick={() => act(alias, "reject")}>
                  这是错的
                </button>
              )}
            </div>
          </article>
        ))}
        <ActionNotice feedback={action.feedback} />
      </section>
      <TmdbSiblingList
        subscriptionId={subscriptionId}
        rows={siblingRows}
        onChanged={async () => {
          await siblings.refetch();
          await aliases.refetch();
          await onApplied();
        }}
      />
    </>
  );
}

/**
 * 挡资源和配日期表是两回事，一句话要把两条轴都交代清楚。
 *
 * 放行过的条目谁也不挡；``blocked`` 的挡资源；而够不够格拿播出日期去推算季号，
 * 看的是它说不说得清自己是同一批集（合集篇把好几集压成一集，番外是另一个故事），
 * 和挡不挡资源无关。写成一句 `usedForDates ? A : B`，「已放行」的条目底下就会
 * 跟着一句「只用来挡资源」，自相矛盾。
 */
function siblingHint(sibling: TmdbSibling): string {
  if (sibling.usedForDates) {
    return sibling.state === "blocked"
      ? "既挡资源，播出日期也可以用来推算季号对照"
      : "播出日期可以用来推算季号对照";
  }
  return sibling.state === "blocked"
    ? "集号和本剧对不上，只用来挡资源"
    : "集号和本剧对不上，不参与季号对照";
}

/**
 * TMDB 把同一部剧拆成了好几条：重剪版、年番、续作，甚至干脆是条重复。
 *
 * 这份名单有两个用处。一是**默认不绑**——「完美世界合集篇」的名字里带着
 * 《完美世界》，子串匹配照样命中，重剪版的集号会被记成正片的。二是当**日期表**，
 * 上面那些对照的偏移就是拿兄弟的播出日期对撞出来的。
 *
 * 自动搜靠的是名字，换了主名的兄弟（《斩神 第2季》之于《斩神之凡尘神域》）未必
 * 搜得出来，所以留了一个直接粘 TMDB ID 的口子。
 */
function TmdbSiblingList({
  subscriptionId,
  rows,
  onChanged,
}: {
  subscriptionId: string;
  rows: TmdbSibling[];
  onChanged: () => Promise<void>;
}) {
  const action = useActionFeedback();
  const [draft, setDraft] = useState("");
  if (!rows.length) return null;
  const setState = (sibling: TmdbSibling, state: TmdbSibling["state"]) =>
    void action.run(async () => {
      const result = await post(
        `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings/${sibling.tmdbId}`,
        { state },
      );
      await onChanged();
      return result;
    }, state === "allowed" ? "已放行，这个条目的资源可以归入本订阅" : "已改回默认不绑");
  const add = () => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings`,
      { tmdbId: Number(draft) },
    );
    setDraft("");
    await onChanged();
    return result;
  }, "已加入名单，默认不绑");
  return (
    <>
      <h3>同族条目</h3>
      <section className="candidate-section">
        {rows.map((sibling) => (
          <article className="candidate" key={sibling.tmdbId}>
            <div>
              <strong>{sibling.title}</strong>
              <p>
                TMDB {sibling.tmdbId}
                {sibling.firstAirDate ? ` · 首播 ${sibling.firstAirDate.slice(0, 10)}` : ""}
                {sibling.marker ? ` · ${sibling.marker}` : ""}
              </p>
              <p>
                <Status
                  value={sibling.state === "allowed" ? "ok" : "warning"}
                  label={
                    sibling.state === "allowed"
                      ? "已放行，资源可归入本订阅"
                      : sibling.state === "duplicate"
                        ? "同名重复条目，不参与拦截"
                        : "默认不绑"
                  }
                />
              </p>
              <p className="form-hint">{siblingHint(sibling)}</p>
            </div>
            {sibling.state !== "duplicate" && (
              <div className="candidate-actions">
                {sibling.state === "blocked" ? (
                  <button disabled={action.busy} onClick={() => setState(sibling, "allowed")}>
                    放行
                  </button>
                ) : (
                  <button disabled={action.busy} onClick={() => setState(sibling, "blocked")}>
                    改回不绑
                  </button>
                )}
              </div>
            )}
          </article>
        ))}
        <div className="candidate-tools">
          <input
            type="number"
            min="1"
            value={draft}
            placeholder="搜漏了就粘 TMDB ID"
            onChange={(event) => setDraft(event.target.value)}
          />
          <button disabled={action.busy || !Number(draft)} onClick={add}>
            加入名单
          </button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    </>
  );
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
}: {
  taskId: string;
  onDone: () => Promise<void>;
  onConfirmed: () => void;
}) {
  const files = useQuery({
    queryKey: ["transfer-files", taskId],
    queryFn: () => api<{ files: TransferFile[] }>(`/api/v1/tasks/${taskId}/transfer-files`),
  });
  const action = useActionFeedback();
  if (files.isLoading) return <Loading />;
  if (files.error) return <ErrorState error={files.error} />;
  const rows = files.data?.files || [];
  if (!rows.length) {
    return <Empty hint="重试会换个源再找一次。">这次转存没有收到视频文件</Empty>;
  }
  return (
    <section className="candidate-section">
      <p>指认后按这一集的季集重命名入库，原文件名不参与命名。</p>
      {rows.map((file) => (
        <article className="candidate" key={file.fileId}>
          <div>
            <strong>{file.name}</strong>
            <p>{fileSizeLabel(file.size)}</p>
          </div>
          <button
            className="primary"
            disabled={action.busy}
            onClick={() => void (async () => {
              // 成功提示会随对话框一起消失，所以这里只报失败；成功由页面来说。
              const outcome = await action.run(async () => {
                await post(`/api/v1/tasks/${taskId}/confirm-file`, { fileId: file.fileId });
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
    queryFn: () => api<any[]>(`/api/v1/tasks/${taskId}/candidates`),
  });
  const action = useActionFeedback();
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const hasCheckable = (candidates.data || []).some((item: any) => item.linkCheckApplicable !== false && item.transferType !== "ed2k" && item.transferType !== "magnet");
  return (
    <section className="candidate-section">
      <div className="candidate-tools">
        {/* Refreshing is what an empty list needs most, so it stays regardless
            of whether there is anything here to check. */}
        <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/refresh`); await candidates.refetch(); await onDone(); return result; }, "候选已刷新")}><RefreshCw size={15} />从资源库刷新</button>
        {hasCheckable && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/check`); await candidates.refetch(); return result; }, "检测已提交")}>检测分享链接</button>}
      </div>
      {!candidates.data?.length ? <Empty hint="还没有检索到可用资源，可以手动触发一次检索。">暂无候选资源</Empty> : candidates.data.map((item: any) => (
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
                force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState),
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

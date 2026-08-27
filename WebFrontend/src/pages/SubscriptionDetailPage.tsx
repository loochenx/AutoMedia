import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, PackagePlus, RefreshCw, Search } from "lucide-react";
import { useEffect, useRef } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, Loading, MoreMenu, PageHeader, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel, episodeStatusLabel, pipelineStageLabel } from "../uiLabels";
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
  // 同一条订阅可以从我的订阅进来，也可以从搜索结果里点进来；返回链接说的是
  // 回到刚才那一屏，所以按地址里还带不带关键词决定怎么称呼它。
  const back = (
    <DetailBackLink to={listUrl("/subscriptions", params)}>
      {params.get("q") ? "返回搜索结果" : "返回我的订阅"}
    </DetailBackLink>
  );
  const detail = useQuery({
    queryKey: ["subscription", subscriptionId],
    queryFn: () => api<any>(`/api/v1/subscriptions/${subscriptionId}`),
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

  const openPack = () => setParams((current) => {
    const next = new URLSearchParams(current);
    next.set("action", "pack");
    return next;
  });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>订阅不存在或已被清理</Empty></>;

  const archived = Boolean(detail.data.archivedAt);
  // 手动补集只对「等待资源」有意义：再往后的集已经有自己的来源和转存了。
  const waitingResource = (detail.data.episodes || []).filter(
    (episode: any) => episode.status === "waiting_resource",
  ).length;
  const actions = (
    <>
      {!archived && detail.data.enabled && (
        <button
          className="primary"
          disabled={action.busy}
          onClick={() => confirmation.ask({
            title: "重新执行订阅",
            message: "将清除当前订阅的历史任务和记录，再同步 Emby 并刷新资源；不影响其他订阅、媒体库和网络资源库。",
            confirmLabel: "重新执行",
            onConfirm: () => void action.run(async () => {
              const result = await post(`/api/v1/subscriptions/${subscriptionId}/restart`);
              await refresh();
              return result;
            }, "订阅流程已开始"),
          })}
        >
          <RefreshCw size={16} />重新执行订阅
        </button>
      )}
      <button
        disabled={action.busy}
        onClick={() => void action.run(async () => {
          const result = await post(`/api/v1/subscriptions/${subscriptionId}/reconcile`);
          await refresh();
          return result;
        }, "核对已开始")}
      >
        <RefreshCw size={16} />立即核对
      </button>
      {!archived && (
        <button
          disabled={action.busy}
          onClick={() => void action.run(async () => {
            const result = await post(`/api/v1/subscriptions/${subscriptionId}/prewarm`);
            await refresh();
            return result;
          }, "预热已开始")}
        >
          <Search size={16} />强制预热资源
        </button>
      )}
      {!archived && waitingResource > 0 && (
        <button disabled={action.busy} onClick={openPack}>
          <PackagePlus size={16} />手动补集
        </button>
      )}
      {archived ? (
        <button
          className="primary"
          disabled={action.busy}
          onClick={() => void action.run(async () => {
            const result = await post(`/api/v1/subscriptions/${subscriptionId}/restore`);
            await refresh();
            return result;
          }, "订阅已恢复")}
        >
          恢复订阅
        </button>
      ) : (
        <MoreMenu
          items={[{
            key: "archive",
            label: "归档",
            danger: true,
            icon: <Archive size={16} />,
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
          }]}
        />
      )}
    </>
  );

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
          <dt>资源刷新</dt><dd>{refreshResultLabels[detail.data.resourceRefresh?.lastResult] || (detail.data.resourceRefresh?.lastResult ? "状态未知" : "尚未执行")}</dd>
          <dt>下次可刷新</dt><dd>{dateTimeLabel(detail.data.resourceRefresh?.nextEligibleAt)}</dd>
        </dl>
        <h3>分集状态</h3>
        <div className="episode-grid" ref={grid}>
          {(detail.data.episodes || []).map((episode: any) => (
            <div
              className={`episode${focusEpisode === `${episode.season}x${episode.episode}` ? " is-focused" : ""}`}
              data-episode={`${episode.season}x${episode.episode}`}
              key={`${episode.season}-${episode.episode}`}
            >
              <div className="episode-head">
                <strong>S{String(episode.season).padStart(2, "0")}E{String(episode.episode).padStart(2, "0")}</strong>
                <Status value={episode.status} label={episodeStatusLabel(episode.status)} />
              </div>
              {episode.functionLabel && <p>{episode.functionLabel}{episode.failureStage ? ` · ${pipelineStageLabel(episode.failureStage)}` : ""}</p>}
              {episode.failure?.message && <p className="form-error">{episode.failure.message}</p>}
              {(episode.canRetry || episode.canCancel || episode.canSelectCandidate || episode.canResearch) && (
                <div className="episode-actions">
                  {episode.canRetry && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${episode.taskId}/retry`); await refresh(); return result; }, "已重新进入队列")}>重试</button>}
                  {episode.canCancel && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${episode.taskId}/cancel`); await refresh(); return result; }, "已请求取消")}>取消</button>}
                  {episode.canSelectCandidate && <button className="primary subtle" onClick={() => setParams((current) => {
                    const next = new URLSearchParams(current);
                    next.set("episode", `${episode.season}x${episode.episode}`);
                    next.set("task", episode.taskId);
                    next.set("action", "candidates");
                    return next;
                  })}>选源</button>}
                  {episode.canResearch && <button disabled={action.busy} onClick={() => void action.run(async () => {
                    const result = await post<{ candidateCount: number }>(`/api/v1/tasks/${episode.taskId}/candidates/refresh`);
                    await refresh();
                    return result;
                  }, (result) => result?.candidateCount
                    ? `已匹配到 ${result.candidateCount} 条候选，可以选源了`
                    : "资源库里仍没有覆盖这一集的资源")}>重新匹配</button>}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>
      {params.get("action") === "pack" && (
        <Dialog title={`手动补集 · 还缺 ${waitingResource} 集`} onClose={closeCandidates}>
          <PackFillDialog
            subscriptionId={subscriptionId}
            onClose={() => {
              closeCandidates();
              action.report({ tone: "success", message: "已排入转存，进度在任务中心" });
            }}
            onDone={refresh}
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

// The episode arrives as the "1x185" the grid uses for its anchors.
function candidateDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "选择资源";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 选择资源`;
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
        <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/refresh`); await candidates.refetch(); await onDone(); return result; }, "候选已刷新")}><RefreshCw size={15} />从网络资源库刷新</button>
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

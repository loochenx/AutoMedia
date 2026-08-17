import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, RefreshCw, Search } from "lucide-react";
import { useEffect, useRef } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, post, safeExternalUrl } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel, episodeStatusLabel, linkStateLabel, pipelineStageLabel, sourceLabel } from "../uiLabels";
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
  const candidateTaskId = params.get("task");
  // Task links carry the episode they are about ("2x6").  Without this the
  // parameter would ride along unused and the user has to find the episode by
  // hand in a grid that can hold a whole season.
  const focusEpisode = params.get("episode");
  const back = <DetailBackLink to={listUrl("/subscriptions", params)}>返回我的订阅</DetailBackLink>;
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
    // Scroll only when the target changes, so clicking 人工选源 on the focused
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

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>订阅不存在或已被清理</Empty></>;

  return (
    <>
      {back}
      <PageHeader title={detail.data.title || "订阅详情"} />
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
              {(episode.canRetry || episode.canCancel || episode.canSelectCandidate) && (
                <div className="episode-actions">
                  {episode.canRetry && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${episode.taskId}/retry`); await refresh(); return result; }, "已重新进入队列")}>重试</button>}
                  {episode.canCancel && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${episode.taskId}/cancel`); await refresh(); return result; }, "已请求取消")}>取消</button>}
                  {episode.canSelectCandidate && <button className="primary subtle" onClick={() => setParams((current) => {
                    const next = new URLSearchParams(current);
                    next.set("episode", `${episode.season}x${episode.episode}`);
                    next.set("task", episode.taskId);
                    next.set("action", "candidates");
                    return next;
                  })}>人工选源</button>}
                </div>
              )}
            </div>
          ))}
        </div>
        {params.get("action") === "candidates" && candidateTaskId && <SubscriptionCandidates taskId={candidateTaskId} onDone={refresh} />}
        <div className="button-row">
          {!detail.data.archivedAt && detail.data.enabled && (
            <button
              className="primary"
              disabled={action.busy}
              onClick={() => {
                if (!confirm("将清除当前订阅的历史任务和记录，再同步 Emby 并刷新资源；不影响其他订阅、媒体库和网络资源库。继续？")) return;
                void action.run(async () => {
                  const result = await post(`/api/v1/subscriptions/${subscriptionId}/restart`);
                  await refresh();
                  return result;
                }, "订阅流程已开始");
              }}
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
          {!detail.data.archivedAt && (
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
          {detail.data.archivedAt ? (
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
            <button
              className="danger"
              disabled={action.busy}
              onClick={() => {
                if (!confirm("归档将停止新任务，历史保留。继续？")) return;
                void action.run(async () => {
                  const result = await api(`/api/v1/subscriptions/${subscriptionId}`, {
                    method: "DELETE",
                  });
                  await refresh();
                  return result;
                }, "已归档");
              }}
            >
              <Archive size={16} />归档
            </button>
          )}
        </div>
        <ActionNotice feedback={action.feedback} />
      </div>
    </>
  );
}

function SubscriptionCandidates({ taskId, onDone }: { taskId: string; onDone: () => Promise<void> }) {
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
      <div className="panel-head"><h3>候选资源</h3>{hasCheckable && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/candidates/check`); await candidates.refetch(); return result; }, "检测已提交")}>检测分享链接</button>}</div>
      {!candidates.data?.length ? <Empty>暂无候选资源</Empty> : candidates.data.map((item: any) => (
        <article className="candidate" key={item.id}>
          <div><strong>{item.title}</strong><p>{sourceLabel(item.source)} · {item.transferLabel || (item.transferType === "ed2k" || item.transferType === "magnet" ? "115 离线下载" : "转存")} · {item.publishedAt ? dateTimeLabel(item.publishedAt) : "发布时间未知"}</p>{item.transferType === "share" && safeExternalUrl(item.transferUrl || item.shareURL) && <p className="break-all"><a href={safeExternalUrl(item.transferUrl || item.shareURL)!} target="_blank" rel="noreferrer">{item.transferUrl || item.shareURL}</a></p>}{item.transferType !== "share" && <p className="break-all">{item.transferUrl || item.shareURL}</p>}{item.transferType === "share" && item.accessCode && <p>访问码 {item.accessCode}</p>}<Status value={item.linkState || (item.transferType === "share" ? "unchecked" : "not_applicable")} label={linkStateLabel(item.linkState || "not_applicable")} /></div>
          <button className="primary" disabled={action.busy || (item.transferType === "share" && item.linkState === "bad")} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${taskId}/select-candidate`, { candidateId: item.id, force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState) }); await onDone(); return result; }, "已选择资源")}>选择资源</button>
        </article>
      ))}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

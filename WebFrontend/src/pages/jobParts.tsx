import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { api, post, safeExternalUrl } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel, linkStateLabel, pipelineStageLabel, sourceLabel } from "../uiLabels";

const pipeline = ["pending_search", "searching", "waiting_resource", "awaiting_selection", "pending_transfer", "transferring", "pending_organize", "organizing", "pending_strm", "generating_strm", "pending_emby", "awaiting_emby", "completed"];

export function childTypeLabel(type?: string) {
  return ({
    pipeline_task: "媒体任务",
    resource_fetch: "资源检索",
    telegram_sync: "Telegram 同步",
  } as Record<string, string>)[type || ""] || type || "关联任务";
}

export function subscriptionUrl(job: { subscriptionId?: string; season?: number; episode?: number }) {
  const params = new URLSearchParams();
  if (job.season != null && job.episode != null) params.set("episode", `${job.season}x${job.episode}`);
  const query = params.toString();
  return `/subscriptions/${encodeURIComponent(job.subscriptionId || "")}${query ? `?${query}` : ""}`;
}

export function jobDetailUrl(jobId: string) {
  return `/jobs/${encodeURIComponent(jobId)}`;
}

export function PipelineSteps({ current }: { current?: string }) {
  const index = pipeline.indexOf(current || "");
  return <ol className="stepper">{pipeline.map((step, position) => <li className={position <= index ? "done" : ""} key={step}>{pipelineStageLabel(step)}</li>)}</ol>;
}

export function formatTime(value?: string) {
  return value ? new Date(value).toLocaleString("zh-CN") : "—";
}

export function formatDuration(seconds?: number | null) {
  if (seconds == null) return "—";
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

export function Candidates({ taskId, onDone }: { taskId: string; onDone: () => void }) {
  const action = useActionFeedback();
  const candidates = useQuery({
    queryKey: ["candidates", taskId],
    queryFn: () => api<any[]>(`/api/v1/tasks/${taskId}/candidates`),
  });
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const refreshFromCatalog = () => void action.run(async () => {
    const result = await post(`/api/v1/tasks/${taskId}/candidates/refresh`);
    await candidates.refetch();
    onDone();
    return result;
  }, "候选已刷新");
  const checkAllLinks = () => void action.run(async () => {
    const result = await post(`/api/v1/tasks/${taskId}/candidates/check`);
    await candidates.refetch();
    return result;
  }, "检测已提交");

  return (
    <section className="candidate-section">
      <div className="panel-head">
        <h3>候选资源</h3>
        <div className="button-row">
          <button disabled={action.busy} onClick={refreshFromCatalog}>
            <RefreshCw size={15} />从网络资源库刷新
          </button>
          <button disabled={action.busy} onClick={checkAllLinks}>检测全部链接</button>
        </div>
      </div>
      <ActionNotice feedback={action.feedback} />
      {!candidates.data?.length ? <Empty>网络资源库中暂无覆盖当前季集的候选</Empty> : candidates.data.map((item: any) => (
        <article className="candidate" key={item.id}>
          <div>
            <strong>{item.title}</strong>
            <p>
              {sourceLabel(item.source)} · {item.publishedAt ? dateTimeLabel(item.publishedAt) : "发布时间未知"}
              {item.coverageKind === "season_pack"
                ? ["ed2k", "magnet"].includes(item.transferType || (item.url || item.transferUrl || "").split(":", 1)[0].toLowerCase())
                  ? " · 整季资源，离线下载完成后自动处理各集"
                  : " · 整季资源，转存完成后自动处理各集"
                : item.coveredEpisodeCount > 1 ? ` · 覆盖 ${item.coveredEpisodeCount} 集` : ""}
            </p>
            {item.transferType === "share" && safeExternalUrl(item.transferUrl || item.shareURL) && <p className="break-all"><a href={safeExternalUrl(item.transferUrl || item.shareURL)!} target="_blank" rel="noreferrer">{item.transferUrl || item.shareURL}</a></p>}
            {item.transferType !== "share" && <p className="break-all">{item.transferUrl || item.shareURL}</p>}
            {item.transferType === "share" && item.accessCode && <p>访问码 {item.accessCode}</p>}
            <Status value={item.linkState || (item.transferType === "share" ? "unchecked" : "not_applicable")} label={linkStateLabel(item.linkState || "not_applicable")} />
          </div>
          <button
            className="primary"
            disabled={action.busy || (item.transferType === "share" && item.linkState === "bad")}
            onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/tasks/${taskId}/select-candidate`, {
                candidateId: item.id,
                force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState),
              });
              onDone();
              return result;
            }, "已选择资源，任务将按当前阶段继续")}
          >
            选择资源
          </button>
        </article>
      ))}
    </section>
  );
}

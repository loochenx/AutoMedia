import { pipelineStageLabel } from "../uiLabels";

const pipeline = ["pending_search", "searching", "waiting_resource", "awaiting_selection", "pending_transfer", "transferring", "pending_organize", "organizing", "pending_strm", "generating_strm", "pending_emby", "awaiting_emby", "completed"];

export function childTypeLabel(type?: string) {
  return ({
    pipeline_task: "媒体任务",
    resource_fetch: "资源检索",
    telegram_sync: "Telegram 同步",
  } as Record<string, string>)[type || ""] || type || "关联任务";
}

// The candidate list lives on the subscription page, which is the only place
// that knows which episode it belongs to; a job links into that dialog rather
// than rendering a second copy of it.
export function subscriptionUrl(
  job: { subscriptionId?: string; season?: number; episode?: number; domainTaskId?: string },
  options?: { candidates?: boolean },
) {
  const params = new URLSearchParams();
  if (job.season != null && job.episode != null) params.set("episode", `${job.season}x${job.episode}`);
  if (options?.candidates && job.domainTaskId) {
    params.set("task", job.domainTaskId);
    params.set("action", "candidates");
  }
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

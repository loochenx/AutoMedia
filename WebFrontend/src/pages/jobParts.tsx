import { pipelineStageLabel } from "../uiLabels";

// 13 个状态摊成 13 个格子，每格只剩几十像素，读出来的是「待转存」和「转存中」
// 的区别——而这两个是同一件事。按阶段合成 5 段，一段里的「待办 / 进行中」归拢
// 到一起，进度条才回到它该回答的问题：走到哪一步了。
const phases: { stage: string; states: string[] }[] = [
  { stage: "search", states: ["pending_search", "searching", "waiting_resource", "awaiting_selection"] },
  { stage: "transfer", states: ["pending_transfer", "transferring"] },
  { stage: "organize", states: ["pending_organize", "organizing"] },
  { stage: "strm", states: ["pending_strm", "generating_strm"] },
  { stage: "emby", states: ["pending_emby", "awaiting_emby", "completed"] },
];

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
  const index = phases.findIndex((phase) => phase.states.includes(current || ""));
  // 入库那一段的最后一个状态就是终点，走到它整条才算走完。
  const finished = current === "completed";
  const stepClass = (position: number) => {
    if (finished || position < index) return "done";
    return position === index ? "current" : "";
  };
  return <ol className="stepper">{phases.map((phase, position) => <li className={stepClass(position)} key={phase.stage}>{pipelineStageLabel(phase.stage)}</li>)}</ol>;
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

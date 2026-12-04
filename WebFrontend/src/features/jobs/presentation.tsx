import type { ConfirmRequest } from "../../components/UI";
import type { JobSummary } from "../../types";
import { pipelineStageLabel, stateLabel } from "../../uiLabels";

// 将待办与执行状态合并为五个业务阶段。
const phases: { stage: string; states: string[] }[] = [
  { stage: "search", states: ["pending_search", "searching", "waiting_resource", "awaiting_selection"] },
  { stage: "transfer", states: ["pending_transfer", "transferring"] },
  { stage: "organize", states: ["pending_organize", "organizing"] },
  { stage: "strm", states: ["pending_strm", "generating_strm"] },
  { stage: "delivery", states: ["pending_delivery", "awaiting_delivery", "completed"] },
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
  job: { subscriptionId?: string | null; season?: number | null; episode?: number | null; domainTaskId?: string | null },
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

type RetryableJob = Pick<JobSummary, "canResubmit" | "deliveryHeld">;

export function jobRetryLabel(job: RetryableJob) {
  return job.canResubmit ? "重新提交转存" : job.deliveryHeld ? "恢复交付" : "重试";
}

export function requestJobRetry(job: RetryableJob, ask: (request: ConfirmRequest) => void, retry: () => void) {
  if (!job.canResubmit) {
    retry();
    return;
  }
  ask({
    title: jobRetryLabel(job),
    message: "先核对原转存，确认无任务和文件后提交一次。",
    confirmLabel: "重新提交",
    danger: false,
    onConfirm: retry,
  });
}

export function isFinishedJob(state: JobSummary["state"] | undefined) {
  return state != null && ["succeeded", "completed", "adopted", "failed", "cancelled"].includes(state);
}

export function jobDetailUrl(jobId: string) {
  return `/jobs/${encodeURIComponent(jobId)}`;
}

type DeliverySummary = Pick<JobSummary,
  "kind" | "completionPolicy" | "state" | "pipelineState" | "businessStage"
  | "assetDeliveryStatus" | "assetDeliveredAt" | "assetDeliveryReason"
  | "deliveryHeld" | "deliveryHoldReason"
>;

function completionState(job: Pick<DeliverySummary, "kind" | "pipelineState" | "state">) {
  // The job API projects completed and adopted media tasks as "succeeded".
  return job.pipelineState || (job.kind === "media_pipeline" && job.state === "succeeded"
    ? "completed" : job.state);
}

function deliveryLabel(job: DeliverySummary) {
  if (job.deliveryHeld) return "交付暂停";
  const state = completionState(job);
  const completed = state === "completed" || state === "adopted";
  if (job.completionPolicy === "asset_delivery_v1") {
    if (completed) return job.assetDeliveryStatus === "delivered" ? "已交付" : "交付待核对";
    if (state === "pending_delivery" || state === "awaiting_delivery") {
      return job.businessStage === "asset_delivery" ? "交付中" : "验证中";
    }
    return null;
  }
  if (completed && job.completionPolicy && !["legacy_emby", "legacy_dual"].includes(job.completionPolicy)) {
    return "策略待核对";
  }
  return null;
}

export function taskStateLabel(job: DeliverySummary) {
  const state = completionState(job);
  return deliveryLabel(job)
    || (job.kind === "media_pipeline" && ["completed", "adopted"].includes(state) ? "已入库" : stateLabel(job.state));
}

export function taskSemantics(job: DeliverySummary) {
  const delivery = deliveryLabel(job);
  if (!delivery) return null;
  if (job.deliveryHeld) return { delivery, deliveryReason: job.deliveryHoldReason };
  return {
    delivery,
    deliveryAt: delivery === "已交付" ? job.assetDeliveredAt : undefined,
    deliveryReason: job.assetDeliveryReason,
  };
}

export function episodeReviewLabel(job: Pick<JobSummary, "kind" | "state" | "error" | "deliveryHeld" | "subscriptionId" | "season" | "episode">) {
  if (job.kind !== "media_pipeline" || job.state !== "failed" || job.deliveryHeld
    || !job.subscriptionId || job.season == null || !job.episode) return null;
  const code = job.error?.code;
  if (code === "transfer_timeout") return "核对原转存";
  if (code && ["file_not_matched", "file_identity_unconfirmed", "file_target_conflict"].includes(code)) {
    return "前往指认文件";
  }
  return null;
}

export function PipelineSteps({ current, completionPolicy, assetDeliveryStatus }: {
  current?: string; completionPolicy?: string | null; assetDeliveryStatus?: string | null;
}) {
  const index = phases.findIndex((phase) => phase.states.includes(current === "adopted" ? "completed" : current || ""));
  // 入库那一段的最后一个状态就是终点，走到它整条才算走完。
  const completed = current === "completed" || current === "adopted";
  const assetDelivered = completionPolicy === "asset_delivery_v1" && completed && assetDeliveryStatus === "delivered";
  const unknownPolicy = completionPolicy && !["asset_delivery_v1", "legacy_emby", "legacy_dual"].includes(completionPolicy);
  const finished = completionPolicy === "asset_delivery_v1" ? assetDelivered : completed && !unknownPolicy;
  const stepClass = (position: number) => {
    if (finished || position < index) return "done";
    return position === index ? "current" : "";
  };
  const finalLabel = completionPolicy === "asset_delivery_v1" ? completed && !assetDelivered ? "交付待核对" : "交付"
    : unknownPolicy && completed ? "策略待核对"
      : unknownPolicy ? "交付" : "历史入库";
  return <ol className="stepper">{phases.map((phase, position) => <li className={stepClass(position)} key={phase.stage}>{phase.stage === "delivery" ? finalLabel : pipelineStageLabel(phase.stage)}</li>)}</ol>;
}

export function formatDuration(seconds?: number | null) {
  if (seconds == null) return "—";
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

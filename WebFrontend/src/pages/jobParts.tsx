import type { ConfirmRequest } from "../components/UI";
import type { JobSummary } from "../types";
import { pipelineStageLabel, stateLabel } from "../uiLabels";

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

const presentationLabels: Record<string, string> = {
  pending: "待识别", waiting: "待识别", unidentified: "待识别",
  indexed: "已识别", identified: "已识别", recognized: "已识别", verified: "已识别",
  not_configured: "待配置", needs_configuration: "待配置",
  reauth_required: "需重登", needs_reauth: "需重登",
  binding_changed: "绑定待核对",
  manual_review: "待核对", needs_review: "待核对", failed: "待核对", unknown: "未核对",
};

type DeliverySummary = Pick<JobSummary,
  "completionPolicy" | "state" | "assetDeliveryStatus" | "assetDeliveredAt" | "assetDeliveryReason"
  | "presentationStatus" | "presentationObservedAt" | "presentationReason" | "deliveryHeld" | "deliveryHoldReason"
>;

export function taskStateLabel(job: Pick<JobSummary, "state" | "kind" | "completionPolicy" | "assetDeliveryStatus" | "deliveryHeld">) {
  if (job.deliveryHeld) return "交付暂停";
  if (job.completionPolicy === "asset_delivery_v1" && job.state === "completed") {
    return job.assetDeliveryStatus === "delivered" ? "已交付" : "交付待核对";
  }
  if (job.completionPolicy && !["asset_delivery_v1", "legacy_emby", "legacy_dual"].includes(job.completionPolicy) && job.state === "completed") return "策略待核对";
  if (job.kind === "media_pipeline" && ["completed", "adopted"].includes(job.state)) return "已入库";
  return stateLabel(job.state);
}

/** 交付回执与播放端索引状态独立呈现。 */
export function taskSemantics(job: DeliverySummary) {
  if (job.deliveryHeld) {
    return { delivery: "交付暂停", presentation: null, deliveryAt: undefined,
      deliveryReason: job.deliveryHoldReason, presentationAt: undefined, presentationReason: undefined };
  }
  if (job.completionPolicy === "asset_delivery_v1") {
    const delivered = job.state === "completed" && job.assetDeliveryStatus === "delivered";
    const delivery = delivered
      ? "已交付"
      : "交付待核对";
    const presentation = presentationLabels[job.presentationStatus || ""] || "状态待核对";
    return { delivery, presentation, deliveryAt: job.assetDeliveredAt, deliveryReason: job.assetDeliveryReason,
      presentationAt: job.presentationObservedAt, presentationReason: job.presentationReason };
  }
  if (job.completionPolicy && !["legacy_emby", "legacy_dual"].includes(job.completionPolicy)) {
    return { delivery: "策略待核对", presentation: null, deliveryAt: undefined, deliveryReason: undefined,
      presentationAt: undefined, presentationReason: undefined };
  }
  return null;
}

export function taskSemanticsSummary(job: DeliverySummary) {
  const semantics = taskSemantics(job);
  if (!semantics) return "";
  const label = taskStateLabel({ ...job, kind: "media_pipeline" });
  return [semantics.delivery !== label ? semantics.delivery : null,
    semantics.presentation ? `播放端${semantics.presentation}` : null].filter(Boolean).join(" · ");
}

export function PipelineSteps({ current, completionPolicy, assetDeliveryStatus }: {
  current?: string; completionPolicy?: string | null; assetDeliveryStatus?: string | null;
}) {
  const index = phases.findIndex((phase) => phase.states.includes(current || ""));
  // 入库那一段的最后一个状态就是终点，走到它整条才算走完。
  const assetDelivered = completionPolicy === "asset_delivery_v1" && current === "completed" && assetDeliveryStatus === "delivered";
  const finished = completionPolicy === "asset_delivery_v1" ? assetDelivered : current === "completed";
  const stepClass = (position: number) => {
    if (finished || position < index) return "done";
    return position === index ? "current" : "";
  };
  const finalLabel = completionPolicy === "asset_delivery_v1" ? current === "completed" && !assetDelivered ? "交付待核对" : "交付"
    : completionPolicy && !["legacy_emby", "legacy_dual"].includes(completionPolicy) ? "策略待核对"
      : "历史入库";
  return <ol className="stepper">{phases.map((phase, position) => <li className={stepClass(position)} key={phase.stage}>{phase.stage === "delivery" ? finalLabel : pipelineStageLabel(phase.stage)}</li>)}</ol>;
}

export function formatDuration(seconds?: number | null) {
  if (seconds == null) return "—";
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

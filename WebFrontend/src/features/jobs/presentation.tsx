import type { ConfirmRequest } from "../../shared/ui";
import type { JobSummary } from "../../types";
import { pipelineStageLabel, pipelineStageLabels, stateLabel, transferReviewLabels, transferWatchLabel } from "../../uiLabels";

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
    episode_gap_search: "缺集补搜",
    episode_gap_review: "核对原转存",
    resource_feed_sync: "订阅源更新",
    telegram_sync: "Telegram 同步",
  } as Record<string, string>)[type || ""] || type || "关联任务";
}

type SubscriptionAction = "candidates" | "mapping" | "files" | "check-transfer";

export function subscriptionUrl(
  job: { subscriptionId?: string | null; season?: number | null; episode?: number | null; domainTaskId?: string | null },
  action?: SubscriptionAction,
) {
  const params = new URLSearchParams();
  if (job.season != null && job.episode != null) params.set("episode", `${job.season}x${job.episode}`);
  if (action === "mapping") {
    params.set("action", action);
  } else if (action && job.domainTaskId) {
    params.set("task", job.domainTaskId);
    params.set("action", action);
  }
  const query = params.toString();
  return `/subscriptions/${encodeURIComponent(job.subscriptionId || "")}${query ? `?${query}` : ""}`;
}

type RetryableJob = Pick<JobSummary, "canResubmit" | "deliveryHeld" | "deliveryHoldCode">;

export function jobRetryLabel(job: RetryableJob) {
  if (job.deliveryHeld && job.deliveryHoldCode === "identity_original_transfer_review") return "继续核对原转存";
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

/** State owns liveness. A task can retain its previous stage while queued or in backoff. */
export function currentJobStage(job: Pick<JobSummary, "state" | "stage" | "watchReason" | "deliveryHeld">) {
  const stage = job.stage;
  if (!stage || job.deliveryHeld || transferWatchLabel(job.watchReason)) return "";
  if (job.state === "running"
    || (job.state === "queued" && (stage === "queued" || stage.startsWith("pending_")))
    || (job.state === "waiting_user" && (stage === "awaiting_selection" || stage === "awaiting_delivery"))
    || (job.state === "waiting_resource" && stage === "waiting_resource")) return pipelineStageLabel(stage);
  return "";
}

/** UI translations only; preserve the original diagnostic and transfer outcome. */
export function timeoutReason(job: Pick<JobSummary, "kind" | "error">): string {
  if (job.kind === "media_pipeline" || !job.error) return "";
  const raw = (job.error.message || job.error.code || "").trim();
  if (/[\u3400-\u9fff]/.test(raw)) return ""; // Preserve an existing user-readable message.
  const match = /\b(readtimeout|connecttimeout|timeouterror)\b/i.exec(raw);
  if (!match) return "";
  return match[1].toLowerCase() === "connecttimeout" ? "连接超时，任务未完成。"
    : match[1].toLowerCase() === "readtimeout" ? "等待响应超时，任务未完成。" : "请求超时，本次执行未完成。";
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

export function taskStateLabel(job: DeliverySummary & { stage?: string | null }) {
  if (job.kind === "episode_source_projection" && job.state === "succeeded" && job.stage === "source_issues") {
    return pipelineStageLabels.source_issues;
  }
  if (job.kind === "episode_gap_search" && job.state === "succeeded") {
    return (job.stage?.startsWith("gap_") && pipelineStageLabels[job.stage]) || "本轮检索已结束";
  }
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

const mappingReviewCodes = new Set([
  "identity_coordinates_review", "identity_candidate_source_changed", "identity_candidate_not_resolved",
  "original_file_target_unconfirmed", "original_file_interpretation_withdrawn", "original_file_mapping_changed",
]);
const originalTransferReviewCodes = new Set([
  "provider_unconfirmed", "offline_unconfirmed", "share_unavailable_uncertain", "duplicate_unresolved",
  "provider_receive_failed", "provider_target_mismatch", "provider_completed_no_files",
  "reservation_reconciliation_required", "identity_equivalent_reservation_requires_reconciliation",
  "identity_original_transfer_review", "identity_mapping_changed", "resource_evidence_changed",
  "original_transfer_failed", "original_file_content_changed",
]);

type ReviewJob = Pick<JobSummary, "watchReason" | "canReviewHeldTransfer" | "kind" | "state" | "error" | "deliveryHeld" | "deliveryHoldCode" |
  "subscriptionId" | "season" | "episode" | "domainTaskId" | "id">;

export function isPriorFileJob(job: Pick<JobSummary, "kind" | "watchReason" | "error">) {
  return job.kind === "media_pipeline" && (job.watchReason === "incomplete_history"
    || job.error?.code === "identity_prior_acquisition_requires_reconciliation");
}

export function episodeReviewAction(job: ReviewJob) {
  if (job.kind !== "media_pipeline") return null;
  if (isPriorFileJob(job)) return { code: "prior_file" as const, label: transferReviewLabels.prior_download.action,
    href: jobDetailUrl(job.id), record: true };
  if (job.watchReason === "no_selectable_source") return null;
  if (job.watchReason) return { code: "original_request" as const, label: "查看转存记录", href: jobDetailUrl(job.id), record: true };
  if (job.canReviewHeldTransfer && job.deliveryHeld && job.subscriptionId && job.domainTaskId) {
    return { code: "original_request" as const, label: transferReviewLabels.files.action, href: subscriptionUrl(job, "files"), record: false };
  }
  const code = (job.deliveryHeld ? job.deliveryHoldCode : job.error?.code) || job.error?.code || "";
  if ((job.deliveryHeld || job.state === "failed" || job.state === "cancelled") && originalTransferReviewCodes.has(code)) {
    return { code: "original_request" as const, label: transferReviewLabels.record.action, href: jobDetailUrl(job.id), record: true };
  }
  if (job.subscriptionId && job.episode && (job.deliveryHeld ? mappingReviewCodes.has(code) : job.state === "failed" && code === "season_unknown")) {
    return { code: "numbering" as const, label: "核对编号", href: subscriptionUrl(job, "mapping"), record: false };
  }
  if (job.state === "failed" && !job.deliveryHeld && job.subscriptionId && job.domainTaskId) {
    if (code === "transfer_timeout") {
      return { code: "original_request" as const, label: transferReviewLabels.timeout.action, href: subscriptionUrl(job, "check-transfer"), record: false };
    }
    if (["file_not_matched", "file_identity_unconfirmed", "file_target_conflict"].includes(code)) {
      return { code: "file_selection" as const, label: transferReviewLabels.files.action, href: subscriptionUrl(job, "files"), record: false };
    }
  }
  return null;
}

export function tracksOriginalTransfer(job: ReviewJob) {
  return job.kind === "media_pipeline" && !isPriorFileJob(job) &&
    (episodeReviewAction(job)?.record === true || job.error?.code === "transfer_timeout");
}

export function resourceWaitAction(job: JobSummary) {
  if (!job.subscriptionId) return null;
  if (job.resourceWait?.reason === "source_numbering" && job.episode) {
    return { code: "numbering" as const, label: "核对资源编号", href: subscriptionUrl(job, "mapping") };
  }
  if (job.resourceWait?.reason === "no_verified_resource") {
    return { code: "refresh_sources" as const, label: "前往资源刷新", href: subscriptionUrl(job) };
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
  // This labels the stage, never the page's one user-facing conclusion.
  const finalLabel = completionPolicy === "asset_delivery_v1" || unknownPolicy ? "交付" : "历史入库";
  return <ol className="stepper">{phases.map((phase, position) => <li className={stepClass(position)} key={phase.stage}>{phase.stage === "delivery" ? finalLabel : pipelineStageLabel(phase.stage)}</li>)}</ol>;
}

export function formatDuration(seconds?: number | null) {
  if (seconds == null) return "—";
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

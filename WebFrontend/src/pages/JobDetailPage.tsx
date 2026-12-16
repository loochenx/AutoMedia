import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DiagnosticDetails } from "../components/DiagnosticDetails";
import { Pause, RefreshCw } from "lucide-react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, post, safeExternalUrl } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import { PipelineSteps, childTypeLabel, episodeReviewAction, formatDuration, isFinishedJob, jobRetryLabel, requestJobRetry, resourceWaitAction, subscriptionUrl, taskSemantics, taskStateLabel, tracksOriginalTransfer } from "../features/jobs/presentation";
import { listUrl } from "./detailNav";
import type { JobDetail } from "../types";
import { dateTimeLabel, episodeOutputLabel, pipelineStageLabel, providerStateLabel, resourceWaitLabels, transferStateLabel } from "../uiLabels";

export function JobDetailPage() {
  const { jobId = "" } = useParams();
  const navigate = useNavigate();
  const { state: returnState } = useLocation();
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: ({ signal }) => api<JobDetail>(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal }),
    enabled: Boolean(jobId),
    refetchInterval: query => {
      const job = query.state.data;
      if (query.state.status === "error" || document.hidden) return false;
      if (job && tracksOriginalTransfer(job) && job.transferState !== "completed") return 10000;
      return isFinishedJob(job?.state) ? false : 3000;
    },
    refetchOnWindowFocus: true,
  });
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post<Partial<Pick<JobDetail, "id">>>(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"] }),
        queryClient.invalidateQueries({ queryKey: ["job", jobId], exact: true }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"] }),
      ]);
      if (path.endsWith("/retry") && result.id && result.id !== job.id) {
        navigate(`/jobs/${encodeURIComponent(result.id)}`, { replace: true, state: returnState });
      }
      return result;
    }, path.endsWith("/cancel") ? "已请求取消" : "已重新排队");
  };

  if (detail.isLoading) return <><BackLink /><Loading /></>;
  if (detail.error) return <><BackLink /><ErrorState error={detail.error} /></>;
  if (!detail.data) return <><BackLink /><Empty>任务不存在或已被清理</Empty></>;

  const job = detail.data;
  const originalTransfer = job.relatedTasks?.find((item) => item.relation === "original_transfer");
  const semantics = taskSemantics(job);
  const review = episodeReviewAction(job);
  const waitAction = resourceWaitAction(job);
  const originalTransferReview = tracksOriginalTransfer(job);
  const diagnosticUrl = `/api/v1/jobs/${encodeURIComponent(job.id)}/diagnostics`;
  const currentReason = job.error?.message || job.deliveryHoldReason
    || (job.resourceWait ? resourceWaitLabels[job.resourceWait.reason] : "")
    || job.providerMessage || job.assetDeliveryReason;
  // 用任务起止时间定位日志；运行中的任务仅限定起点。
  const logWindow = new URLSearchParams({ view: "logs" });
  const windowStart = job.startedAt || job.createdAt;
  if (windowStart) logWindow.set("since", windowStart);
  if (job.completedAt) logWindow.set("until", job.completedAt);
  return (
    <>
      <BackLink />
      <PageHeader title={job.title || "任务详情"} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack">
        <div className="detail-hero">
          <Status value={job.state} label={taskStateLabel(job)} />
          {/* 媒体任务由步骤条展示阶段，避免重复。 */}
          {job.kind !== "media_pipeline" && <strong>{pipelineStageLabel(job.stage)}</strong>}
        </div>
        {job.episodeOutput && <p className="muted">任务整理编号 {episodeOutputLabel(job.episodeOutput)}</p>}
        {job.error && (
          <section className="failure-panel" role="alert">
            <p className="failure-message">{job.error.message || (job.error.code ? `作业执行失败（${job.error.code}）` : "作业执行失败")}</p>
          </section>
        )}
        {!job.error && currentReason && <p className="job-current-reason">{currentReason}</p>}
        {job.resourceWait?.retryAt && <p className="job-next-step">重试时间 {dateTimeLabel(job.resourceWait.retryAt)}</p>}
        {(review || originalTransferReview || job.canSelectCandidate || job.canRetry || job.canCancel || (job.module === "media" && job.subscriptionId)) && <div className="button-row job-next-actions" aria-label="下一步操作">
          {review && !review.record && <button className="primary" onClick={() => navigate(review.href)}>{review.label}</button>}
          {!review && waitAction && <button className="primary" onClick={() => navigate(waitAction.href)}>{waitAction.label}</button>}
          {!review && job.subscriptionId && job.canSelectCandidate && <button className="primary" onClick={() => navigate(subscriptionUrl(job, "candidates"))}>选源</button>}
          {job.canRetry && (!review || job.deliveryHeld) && (
            <button className={review ? undefined : "primary"} disabled={action.busy} onClick={() => requestJobRetry(job, confirmation.ask,
              () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`))}><RefreshCw size={16} />{jobRetryLabel(job)}</button>
          )}
          {job.canCancel && !review && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`)}><Pause size={16} />安全取消</button>}
          {originalTransferReview && <button className={review?.record ? "primary" : undefined} disabled={action.busy}
            onClick={() => void action.run(() => Promise.all([
              detail.refetch({ throwOnError: true }),
              queryClient.invalidateQueries({ queryKey: ["diagnostics", diagnosticUrl], exact: true }),
            ]), "已刷新原转存记录")}><RefreshCw size={16} />刷新原转存状态</button>}
          {(!review || review.record) && !waitAction && job.module === "media" && job.subscriptionId && <button onClick={() => navigate(subscriptionUrl(job))}>查看订阅</button>}
        </div>}
        {job.transferState && <details className="transfer-status panel secondary-details">
          <summary>{job.transferLabel || (job.transferType === "ed2k" || job.transferType === "magnet" ? "115 离线下载" : "转存")}详情<span className="disclosure-meta">{transferStateLabel(job.transferState)}</span></summary>
          <div className="detail-grid">
            <span>115 状态</span><strong>{providerStateLabel(job.providerState)}</strong>
            {job.providerCode && <><span>115 返回码</span><strong>{job.providerCode}</strong></>}
            {job.providerReceiveId && <><span>接收任务</span><strong>{job.providerReceiveId}</strong></>}
            {job.providerProgress != null && <><span>处理进度</span><strong>{job.providerProgress}%</strong></>}
            {job.providerMessage && <><span>最近结果</span><strong>{job.providerMessage}</strong></>}
            {(job.transferUrl || job.shareUrl) && <><span>{job.transferType === "ed2k" ? "电驴地址" : job.transferType === "magnet" ? "磁力地址" : "转存地址"}</span><strong className="break-all">{job.transferUrl || job.shareUrl}</strong></>}
            {job.transferType === "share" && job.accessCode && <><span>访问码</span><strong>{job.accessCode}</strong></>}
            {/* 这几项都可能没有值，写成「未选择 / — / 单集转存」只是把空行占满，
                读的人还得先分辨哪几行是真的。没有就不占地方。 */}
            {job.targetDir && <><span>临时目录</span><strong>{job.targetDir}</strong></>}
            {job.elapsedSeconds != null && <><span>已等待</span><strong>{formatDuration(job.elapsedSeconds)}</strong></>}
            {job.nextCheckAt && <><span>下次检查</span><strong>{dateTimeLabel(job.nextCheckAt)}</strong></>}
            {job.lastReceiveCheckedAt && <><span>上次核对</span><strong>{dateTimeLabel(job.lastReceiveCheckedAt)}</strong></>}
            {job.sharedTransfer && <><span>共享季包</span><strong>{`${job.relatedEpisodeCount || 0} 集共用一次转存`}</strong></>}
          </div>
        </details>}
        {semantics && <section className="panel">
          <div className="panel-head"><h3>交付状态</h3></div>
          <div className="detail-grid">
            <span>资产交付</span><strong>{semantics.delivery}</strong>
            {semantics.deliveryAt && <><span>交付时间</span><strong>{dateTimeLabel(semantics.deliveryAt)}</strong></>}
            {semantics.deliveryReason && semantics.deliveryReason !== currentReason && <><span>交付说明</span><strong>{semantics.deliveryReason}</strong></>}
          </div>
        </section>}
        {job.kind === "media_pipeline" && <PipelineSteps current={job.pipelineState || undefined} completionPolicy={job.completionPolicy} assetDeliveryStatus={job.assetDeliveryStatus} />}
        {originalTransfer && <Link className="button-link" to={`/jobs/${encodeURIComponent(originalTransfer.id)}`}>{originalTransfer.title}</Link>}
        {windowStart && <Link className="button-link job-log-link" to={`/jobs?${logWindow}`}>查看同期运行日志</Link>}
        <DiagnosticDetails key={`${job.id}:${originalTransferReview}`} url={diagnosticUrl} showOriginalTransfer={originalTransferReview} />
        <details className="secondary-details job-run-details">
          <summary>执行记录与任务信息{Boolean(job.events?.length) && <span className="disclosure-meta">{job.events?.length} 条</span>}</summary>
          <p className="muted">功能：{job.functionLabel || "系统作业"}</p>
          {job.error?.code && <p className="failure-code">错误标识 {job.error.code}</p>}
          <div className="timeline-head">
            <h3>执行时间线</h3>
          </div>
          <ol className="timeline">
            {(job.events || []).map((event) => (
              <li key={event.id}>
                <strong>{event.stage ? pipelineStageLabel(event.stage) : stateLabel(event.toState || "")}</strong>
                {/* 整理去重会写成多行：结论一行，留下/删除/判定依据各一行。
                    拆成一个个 <p> 而不是靠 CSS 的 pre-line——换行是内容的结构，
                    不该由一条随时可能被改掉的样式来兜。 */}
                {String(event.detail || "").split("\n").filter(Boolean).map((line: string, index: number) => (
                  <p key={index} className={index ? "sub" : undefined}>{line}</p>
                ))}
                {event.accessCode && <p>访问码 {event.accessCode}</p>}
                {safeExternalUrl(event.shareUrl) && <p className="break-all"><a href={safeExternalUrl(event.shareUrl)!} target="_blank" rel="noreferrer">{event.shareUrl}</a></p>}
                <time>{dateTimeLabel(event.createdAt)}</time>
              </li>
            ))}
          </ol>
        </details>
        {!!job.children?.length && <><h3>阻塞子项</h3><div className="list">{job.children.map((child) => <div className="list-row" key={child.id}><strong>{child.title}</strong><span>{childTypeLabel(child.type)}</span></div>)}</div></>}
      </div>
    </>
  );
}

function BackLink() {
  const { state } = useLocation();
  if (typeof state?.gapSearch === "string") {
    return <DetailBackLink to={listUrl("/subscriptions/gaps", new URLSearchParams(state.gapSearch))}>返回缺集管理</DetailBackLink>;
  }
  const search = new URLSearchParams(typeof state?.jobSearch === "string" ? state.jobSearch : "");
  return <DetailBackLink to={listUrl("/jobs", search)}>返回任务中心</DetailBackLink>;
}

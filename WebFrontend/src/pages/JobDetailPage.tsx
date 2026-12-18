import { ReviewNextLink } from "../components/ReviewNextLink";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DiagnosticDetails } from "../components/DiagnosticDetails";
import { useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, post, safeExternalUrl } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import { checkEpisodeSearch, episodeWorkActive, episodeWorkLabel, queueEpisodeSearch, refreshEpisodeViews } from "../features/episodes/episodeWork";
import { PipelineSteps, childTypeLabel, episodeReviewAction, formatDuration, isFinishedJob, jobDetailUrl, jobRetryLabel, requestJobRetry, resourceWaitAction, subscriptionUrl, taskSemantics, taskStateLabel, tracksOriginalTransfer } from "../features/jobs/presentation";
import { listUrl } from "./detailNav";
import type { JobDetail } from "../types";
import { dateTimeLabel, episodeOutputLabel, pipelineStageLabel, providerStateLabel, resourceWaitLabels, transferStateLabel } from "../uiLabels";

function searchIsCurrent(job: JobDetail) {
  return job.kind === "media_pipeline"
    && ["pending_search", "searching", "waiting_resource"].includes(job.pipelineState || job.state);
}

export function JobDetailPage() {
  const { jobId = "" } = useParams();
  const navigate = useNavigate();
  const { state: returnState } = useLocation();
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [uncertainJob, setUncertainJob] = useState<string | null>(null);
  const [accepted, setAccepted] = useState<{ owner: string; id: string } | null>(null);
  const checkOnly = uncertainJob === jobId;
  const acceptedSearch = accepted?.owner === jobId ? accepted.id : null;
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: ({ signal }) => api<JobDetail>(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal }),
    enabled: Boolean(jobId),
    refetchInterval: query => {
      const job = query.state.data;
      if (query.state.status === "error" || document.hidden) return false;
      if (job?.episodeWork?.kind === "review" && episodeWorkActive(job.episodeWork)) return 3000;
      if (job && searchIsCurrent(job) && (episodeWorkActive(job.episodeWork)
        || (acceptedSearch && job.episodeWork?.jobId !== acceptedSearch) || checkOnly)) return 3000;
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
        queryClient.invalidateQueries({ queryKey: ["decision-inbox"] }),
        queryClient.invalidateQueries({ queryKey: ["subscriptions", "gaps"] }),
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
  const inSearch = searchIsCurrent(job);
  // A previous search stays useful as history, not as the live transfer status.
  const hiddenSearchWork = job.episodeWork?.kind === "search" && !inSearch;
  const work = hiddenSearchWork ? null : job.episodeWork;
  const lastSearch = hiddenSearchWork && !episodeWorkActive(job.episodeWork) ? job.episodeWork : null;
  const workPending = episodeWorkActive(work) || Boolean(inSearch && acceptedSearch && work?.jobId !== acceptedSearch);
  const providerIsProcessing = job.pipelineState === "transferring" && job.state === "running"
    && (job.providerState === "pending" || job.providerState === "processing" || job.providerState === "queued");
  const waitsAutomatically = job.resourceWait?.reason === "link_backoff";
  const currentReason = job.episodeReviewResult || job.error?.message || job.deliveryHoldReason
    || (job.resourceWait ? resourceWaitLabels[job.resourceWait.reason] : "")
    || job.providerMessage || job.assetDeliveryReason || (job.error?.code ? `执行失败（${job.error.code}）` : "");
  const openEpisodeAction = (href: string) => navigate(href, {
    state: { ...returnState, episodeActionBack: jobDetailUrl(job.id), jobReturnState: returnState },
  });
  // 用任务起止时间定位日志；运行中的任务仅限定起点。
  const logWindow = new URLSearchParams({ view: "logs" });
  const windowStart = job.startedAt || job.createdAt;
  if (windowStart) logWindow.set("since", windowStart);
  if (job.completedAt) logWindow.set("until", job.completedAt);
  return (
    <>
      {!returnState?.decision && <BackLink />}
      <ReviewNextLink/>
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
        {currentReason && !workPending && (job.error && !job.episodeReviewResult && !workPending
          ? <section className="failure-panel" role="alert"><p className="failure-message">{currentReason}</p></section>
          : <p className="job-current-reason">{currentReason}</p>)}
        {providerIsProcessing && <p role="status">
          115 {providerStateLabel(job.providerState)}{job.nextCheckAt ? ` · 下次检查 ${dateTimeLabel(job.nextCheckAt)}` : ""}
        </p>}
        {work ? <p role="status">
          {episodeWorkLabel(work)}{work.nextRunAt ? ` · ${dateTimeLabel(work.nextRunAt)}` : ""}
        </p> : workPending && <p role="status">补搜已排队</p>}
        {job.resourceWait?.retryAt && <p className="job-next-step">重试时间 {dateTimeLabel(job.resourceWait.retryAt)}</p>}
        <div className="job-next-actions" aria-label="下一步操作">
          {inSearch && checkOnly ? <button disabled={action.busy} onClick={() => void action.run(async () => {
            if (!job.domainTaskId) return null;
            const current = await checkEpisodeSearch([job.domainTaskId]);
            if (current) setAccepted({ owner: jobId, id: current.jobId });
            setUncertainJob(null);
            void refreshEpisodeViews(queryClient);
            return current;
          }, result => result ? "已确认补搜接单" : "尚未找到接单记录，可用同一请求再次确认提交")}>查看提交结果</button>
            : workPending || waitsAutomatically ? null
            : review && !review.record ? <button className="primary" onClick={() => openEpisodeAction(review.href)}>{review.label}</button>
            : waitAction && job.resourceWait?.reason === "source_numbering" ? <button className="primary" onClick={() => openEpisodeAction(waitAction.href)}>{waitAction.label}</button>
            : job.subscriptionId && job.canSelectCandidate ? <button className="primary" onClick={() => openEpisodeAction(subscriptionUrl(job, "candidates"))}>选择资源</button>
            : job.canSearchGap && job.domainTaskId ? <button className="primary" disabled={action.busy} onClick={() => void action.run(async () => {
              try {
                const accepted = await queueEpisodeSearch([job.domainTaskId!]);
                setAccepted({ owner: jobId, id: accepted.jobId });
              } catch (error) {
                if (error instanceof Error && error.cause) setUncertainJob(jobId);
                throw error;
              } finally {
                void refreshEpisodeViews(queryClient);
              }
            }, "补搜已登记")}>{action.busy ? "正在提交…" : "补搜本集"}</button>
            : job.canRetry && !review ? <button className="primary" disabled={action.busy}
              onClick={() => requestJobRetry(job, confirmation.ask, () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`))}>
              {action.busy ? "正在提交…" : jobRetryLabel(job)}
            </button> : null}
          {(job.canCancel || originalTransferReview || job.subscriptionId) && <details className="secondary-details">
            <summary>更多操作</summary>
            <div className="button-row">
              {job.canCancel && !workPending && !review && <button disabled={action.busy}
                onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`)}>安全取消</button>}
              {originalTransferReview && <button disabled={action.busy}
                onClick={() => void action.run(() => Promise.all([
                  detail.refetch({ throwOnError: true }),
                  queryClient.invalidateQueries({ queryKey: ["diagnostics", diagnosticUrl], exact: true }),
                ]), "已读取原转存记录，未重新发起核查")}>读取最新记录</button>}
              {job.subscriptionId && <Link to={subscriptionUrl(job)}>查看订阅</Link>}
              {review && job.deliveryHeld && job.canRetry && !workPending && <button disabled={action.busy}
                onClick={() => requestJobRetry(job, confirmation.ask, () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`))}>
                {jobRetryLabel(job)}
              </button>}
            </div>
          </details>}
        </div>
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
            {job.nextCheckAt && !providerIsProcessing && <><span>下次检查</span><strong>{dateTimeLabel(job.nextCheckAt)}</strong></>}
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
          {lastSearch && <p className="muted">上次补搜：{episodeWorkLabel(lastSearch)}</p>}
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
  if (typeof state?.subscriptionBack === "string" && /^\/subscriptions\/[^/]/.test(state.subscriptionBack)) {
    return <DetailBackLink to={state.subscriptionBack}>返回订阅</DetailBackLink>;
  }
  const search = new URLSearchParams(typeof state?.jobSearch === "string" ? state.jobSearch : "");
  return <DetailBackLink to={listUrl("/jobs", search)}>返回任务中心</DetailBackLink>;
}

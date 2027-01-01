import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { readInboxReturn } from "../jobSubscriptionVisit";
import { JobSubscriptionLink } from "../components/JobSubscriptionLink";
import { jobLogWindow } from "../jobLogWindow";
import { relatedJobOrigin } from "../jobListOrigin";
import { decisionHref,useDecisionLinks } from "../decisionInbox";
import { BlockedSources } from "../components/BlockedSources";
import { TransferFacts } from "../components/TransferFacts";
import { useVerifiedFileReceipt } from "../fileReviewState";
import { useFileReviewSession } from "../../auth/AuthContext";
import { PriorFileRecord } from "../components/PriorFileRecord";
import { TransferRecord } from "../components/TransferRecord";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRetainPosterPages } from "../../../shared/components/posterReturn";
import { DiagnosticDetails } from "../../../shared/components/DiagnosticDetails";
import { useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, api, post, safeExternalUrl } from "../../../api";
import { ActionNotice, type HeaderAction, SecondaryActions, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../../../shared/ui";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { channelSearchHistory, checkEpisodeSearch, episodeWorkActive, episodeWorkLabel, queueEpisodeSearch, refreshEpisodeViews } from "../../episodes/episodeWork";
import { PipelineSteps, currentJobStage, timeoutReason, childTypeLabel, episodeReviewAction, formatDuration, isFinishedJob, jobDetailUrl, jobRetryLabel, requestJobRetry, resourceWaitAction, subscriptionUrl, taskSemantics, taskStateLabel, tracksOriginalTransfer } from "../presentation";
import { gapOriginUrl, listUrl } from "../../../shared/lib/detailNav";
import type { JobDetail } from "../../../types";
import { transferWatchLabel, dateTimeLabel, episodeOutputLabel, pipelineEventLabel, providerStateLabel, resourceWaitLabels, transferStateLabel } from "../../../uiLabels";

function jobReturnUrl(state?: {jobListPath?: string; jobSearch?: string} | null) {
  const path = state?.jobListPath;
  return listUrl(path === "/jobs/queue" || path === "/jobs/inbox" ? path : "/jobs",
    new URLSearchParams(typeof state?.jobSearch === "string" ? state.jobSearch : ""));
}

function searchIsCurrent(job: JobDetail) {
  return job.kind === "media_pipeline"
    && ["pending_search", "searching", "waiting_resource"].includes(job.pipelineState || job.state);
}

function transientReadError(error: Error) {
  return !(error instanceof ApiError) || error.status === 408 || error.status === 429 || error.status >= 500;
}

const publicFailureReasons: Record<string, string> = {
  transfer_timeout: "下载超时，请先核对原转存，勿重复提交。",
  provider_unconfirmed: "转存结果尚未确认，请核对 115 回执和目标目录。",
  offline_unconfirmed: "下载结果未确认，请先核对原转存，勿重复提交。",
  share_receive_rejected: "115 未接受这次转存，请检查云盘目录和登录状态。",
  file_not_matched: "未匹配到本集视频，请核对文件或换源。",
  season_unknown: "季号未确认，请核对编号或换源。",
};

const providerOutcomes: Record<string, string> = {
  failed: "115 未能完成这次处理。",
  not_found: "115 尚未返回本次处理记录。",
  duplicate: "115 提示已有记录，尚未核对文件。",
  already_received: "115 提示已有记录，尚未核对文件。",
  unknown: "115 暂未确认本次处理结果。",
};

function publicJobReason(job: JobDetail) {
  if (job.watchReason === "record") return "";
  if (job.watchReason === "no_selectable_source") return "当前来源均不可选，未重新下载。";
  const message = job.error?.message;
  const businessError = timeoutReason(job) || (message !== job.providerMessage && message !== job.error?.code ? message : "");
  const known = job.episodeReviewResult || job.deliveryHoldReason || businessError
    || (job.resourceWait ? resourceWaitLabels[job.resourceWait.reason] : "")
    || job.assetDeliveryReason;
  if (known) return known;
  const code = job.error?.code;
  if (code === "connecttimeout") return "连接超时，任务未完成。";
  if (code === "readtimeout") return "等待响应超时，任务未完成。";
  if (code && Object.hasOwn(publicFailureReasons, code)) return publicFailureReasons[code];
  const outcome = job.historicalTransfer ? null : job.providerState;
  if (outcome && Object.hasOwn(providerOutcomes, outcome)) return providerOutcomes[outcome];
  return job.state === "failed" ? "任务未完成，暂无可核实的失败原因。" : "";
}

export function JobDetailPage() {
  const { jobId = "" } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { state: returnState, search: returnQuery } = location;
  useRetainPosterPages(jobReturnUrl(returnState));
  const canonical = useDecisionLinks();
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [uncertainJob, setUncertainJob] = useState<string | null>(null);
  const [accepted, setAccepted] = useState<{ owner: string; id: string } | null>(null);
  const [priorFor, setPriorFor] = useState(() => typeof returnState?.showPriorFile === "string" ? "media:" + returnState.showPriorFile : "");
  const [factsFor, setFactsFor] = useState("");
  const [sourcesFor, setSourcesFor] = useState("");
  const checkOnly = uncertainJob === jobId;
  const acceptedSearch = accepted?.owner === jobId ? accepted.id : null;
  const poll = useVisiblePollInterval(3000);
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: ({ signal }) => api<JobDetail>(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal }),
    enabled: Boolean(jobId),
    ...(returnState?.fileReceiptOrigin || returnState?.fileReviewSourceReturn ? {refetchOnMount: "always" as const} : {}),
    retry: (attempt, error) => attempt < 1 && transientReadError(error),
    refetchInterval: query => {
      const job = query.state.data;
      if (!poll) return false;
      if (query.state.error) return job && transientReadError(query.state.error) ? 10000 : false;
      if (job?.episodeWork?.kind === "review" && episodeWorkActive(job.episodeWork)) return poll;
      if (job && searchIsCurrent(job) && (episodeWorkActive(job.episodeWork)
        || (acceptedSearch && job.episodeWork?.jobId !== acceptedSearch) || checkOnly)) return poll;
      if (job && tracksOriginalTransfer(job) && job.transferState !== "completed") return 10000;
      return isFinishedJob(job?.state) ? false : poll;
    },
    refetchOnWindowFocus: true,
  });
  const act = async (path: string) => {
    if (queryClient.getQueryState(["job", jobId])?.error) return;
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
        navigate(`${jobDetailUrl(result.id)}${returnQuery}`, { replace: true, state: returnState });
      }
      return result;
    }, path.endsWith("/cancel") ? "已请求取消" : "已重新排队");
  };

  const refresh = <Button variant="outline" type="button" disabled={detail.isFetching} onClick={() => void detail.refetch()}>
    {detail.isFetching ? "正在读取…" : "重新读取"}
  </Button>;
  if (detail.isLoading) return <><BackLink /><Loading /></>;
  if (detail.error instanceof ApiError && detail.error.status === 404) {
    return <><BackLink /><Empty>任务不存在或已被清理</Empty></>;
  }
  if (detail.error && (!detail.data || !transientReadError(detail.error))) {
    return <><BackLink /><ErrorState error={detail.error} />{refresh}</>;
  }
  if (!detail.data) return <><BackLink /><Empty>任务不存在或已被清理</Empty></>;

  const job = detail.data;
  const stale = Boolean(detail.error);
  const originalTransfer = job.relatedTasks?.find((item) => item.relation === "original_transfer");
  const semantics = taskSemantics(job);
  const review = episodeReviewAction(job);
  const waitAction = resourceWaitAction(job);
  const originalTransferReview = tracksOriginalTransfer(job);
  // A new order may arrive after the detail loaded. Follow the specific receipt
  // displayed on screen, not the episode alias a second time.
  const diagnosticId = job.kind === "acquisition_order" && job.domainTaskId ? `order:${job.domainTaskId}` : job.id;
  const diagnosticUrl = `/api/v1/jobs/${encodeURIComponent(diagnosticId)}/diagnostics`;
  const inSearch = searchIsCurrent(job);
  // A previous search stays useful as history, not as the live transfer status.
  const hiddenSearchWork = job.episodeWork?.kind === "search" && (!inSearch || channelSearchHistory(job.episodeWork));
  const work = hiddenSearchWork ? null : job.episodeWork;
  const lastSearch = hiddenSearchWork && !episodeWorkActive(job.episodeWork) ? job.episodeWork : null;
  const workPending = episodeWorkActive(work) || Boolean(inSearch && acceptedSearch && job.episodeWork?.jobId !== acceptedSearch);
  const historicalTransfer = job.historicalTransfer ?? (
    Boolean(job.transferState) && (["failed", "cancelled", "succeeded"].includes(job.state)
      || ["completed", "failed", "cancelled", "timed_out"].includes(job.transferState || ""))
  );
  const providerIsProcessing = !historicalTransfer && job.pipelineState === "transferring" && job.state === "running"
    && (job.providerState === "pending" || job.providerState === "processing" || job.providerState === "queued");
  const waitsAutomatically = job.resourceWait?.reason === "link_backoff";
  const currentReason = publicJobReason(job);
  const stateLabelText = transferWatchLabel(job.watchReason) ?? taskStateLabel(job);
  const stage = job.kind !== "media_pipeline" ? currentJobStage(job) : "";
  const deliveryNote = job.watchReason !== "record" && semantics?.deliveryReason !== currentReason && semantics?.deliveryReason !== stateLabelText
    ? semantics?.deliveryReason : undefined;
  const decisionReturn = gapOriginUrl(new URLSearchParams(returnQuery), returnState?.gapSearch)
    ?? (location.pathname + returnQuery);
  const openEpisodeAction = (href: string) => canonical && job.kind === "media_pipeline" && job.domainTaskId &&
      (review?.code === "numbering" || review?.code === "file_selection" || review?.code === "original_request" ||
        waitAction?.code === "numbering" || job.canSelectCandidate) &&
      new URLSearchParams(returnQuery).get("pending") !== job.id ?
    navigate(decisionHref("media:" + job.domainTaskId, undefined, undefined, decisionReturn), {
      state: { backgroundLocation: location, decisionReturn, decisionReturnState: returnState },
    }) : navigate(href, {
    state: { ...returnState, episodeActionBack: `${jobDetailUrl(job.id)}${returnQuery}`, jobReturnState: returnState },
  });
  const canChooseSource = Boolean(job.subscriptionId && job.canSelectCandidate);
  const canCancel = job.canCancel && !workPending && !review;
  const canResume = review && review.code !== "prior_file" && job.deliveryHeld && job.canRetry && !workPending;
  const showRecord = review?.record && review.code !== "prior_file" && !workPending;
  const showReason = currentReason && currentReason !== stateLabelText && !workPending &&
    !(showRecord && ["provider_unconfirmed", "offline_unconfirmed", "identity_original_transfer_review"].includes(job.error?.code || ""));
  const refreshLocal = () => void action.run(() => Promise.all([
    detail.refetch({ throwOnError: true }),
    queryClient.invalidateQueries({queryKey:["transfer-facts", job.id], exact:true},{throwOnError:true}),
    queryClient.invalidateQueries({ queryKey: ["diagnostics", diagnosticUrl], exact: true }),
  ]), "已刷新本地记录，未查询 115");
  const prior = review?.code === "prior_file";
  const readRecord = prior && job.domainTaskId ? <Button type="button" variant="outline" aria-expanded={priorFor === job.id}
    onClick={() => setPriorFor(priorFor === job.id ? "" : job.id)}>{review.label}</Button> : originalTransferReview && (
    <Button variant={review?.record ? "default" : "outline"} disabled={action.busy}
      onClick={refreshLocal}>刷新本地记录</Button>
  );
  const secondary: HeaderAction[] = [];
  if (originalTransferReview && !review?.record) secondary.push({
    key:"refresh", label:"刷新本地记录", disabled:action.busy, onSelect:refreshLocal,
  });
  if (canResume) secondary.push({
    key:"resume", label:jobRetryLabel(job), disabled:action.busy,
    onSelect:() => requestJobRetry(job, confirmation.ask, () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`)),
  });
  const showNext = (inSearch && checkOnly) || (!workPending && !waitsAutomatically && (
    review || (waitAction && job.resourceWait?.reason === "source_numbering") ||
    canChooseSource || (job.canSearchGap && job.domainTaskId) ||
    (job.canRetry && !review)
  ));
  const logWindow = jobLogWindow(job);
  return (
    <>
      {!returnState?.decision && <BackLink authorized={!stale && detail.isFetchedAfterMount && job.id === jobId} />}
      <ReviewNextLink/>
      <PageHeader title={job.title || "任务详情"} />
      {!stale && confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {stale && <div className="row-actions">
        <p role="status">暂时无法刷新，显示上次读取的结果 · {dateTimeLabel(new Date(detail.dataUpdatedAt).toISOString())}</p>{refresh}
      </div>}
      <div className="detail-stack">
        <div className="detail-hero">
          <Status value={job.state} label={stateLabelText} />
          {/* 媒体任务由步骤条展示阶段，避免重复。 */}
          {stage && stage !== stateLabelText && <strong>{stage}</strong>}
        </div>
        {showReason && ((job.state === "failed" || job.error) && !job.episodeReviewResult
          ? <section className="failure-panel" role="alert"><p className="failure-message">{currentReason}</p></section>
          : <p className="job-current-reason">{currentReason}</p>)}
        {job.watchReason === "no_selectable_source" && job.domainTaskId && !stale && <details
          open={sourcesFor === job.id} onToggle={(event) => setSourcesFor(event.currentTarget.open ? job.id : "")}>
          <summary>查看候选来源</summary>
          {sourcesFor === job.id && <BlockedSources taskId={job.domainTaskId} reloadTask={async () => {
            await Promise.all([detail.refetch({ throwOnError: true }), refreshEpisodeViews(queryClient),
              queryClient.invalidateQueries({queryKey: ["decision-inbox"]})]);
          }} />}
        </details>}
        {(showRecord || job.watchReason === "no_selectable_source") && <TransferFacts key={`facts:${job.id}`} jobId={job.id} parentUpdatedAt={detail.dataUpdatedAt} />}
        {showRecord && <TransferRecord key={`record:${job.id}`} job={job} />}
        {providerIsProcessing && <p role="status">
          上次记录：115 {providerStateLabel(job.providerState)}{job.nextCheckAt ? ` · 下次检查 ${dateTimeLabel(job.nextCheckAt)}` : ""}
        </p>}
        {job.kind === "temp_import_run" && <Link to={"/library/import?"+new URLSearchParams({run:job.id.replace(/^job:/,"")})}>查看人工入库记录</Link>}
        {job.kind === "temp_import_group_action" && job.importGroup && <Link to={"/library/import?"+new URLSearchParams({run:job.importGroup.runId,group:job.importGroup.groupId})}>{job.importGroup.phase==="not_started"?"核对并重试原文件":"查看原分组记录"}</Link>}
        {job.nextOperationAt && <p className="muted">同一计划下次执行 · {dateTimeLabel(job.nextOperationAt)}</p>}
        {job.laterSuccess && <p role="status">同一范围的后续执行已成功 · {dateTimeLabel(job.laterSuccess.completedAt)}{" "}
          <Link to={jobDetailUrl(job.laterSuccess.jobId)} state={relatedJobOrigin(returnState)}>查看后续结果</Link></p>}
        {work ? <p role="status">
          {episodeWorkLabel(work)}{work.nextRunAt ? ` · ${dateTimeLabel(work.nextRunAt)}` : ""}
        </p> : workPending && <p role="status">补搜已排队</p>}
        {job.resourceWait?.nextSearchAt && !workPending && <p className="job-next-step">下次补搜计划 {dateTimeLabel(job.resourceWait.nextSearchAt)}</p>}
        {job.resourceWait?.retryAt && <p className="job-next-step">重试时间 {dateTimeLabel(job.resourceWait.retryAt)}</p>}
        {!stale && !workPending && !waitsAutomatically && !review && !waitAction && !checkOnly && !canChooseSource &&
          (job.canSearchGap && job.domainTaskId ? <p className="job-next-step">补搜会重新查找本集资源。找到后按订阅规则处理。</p>
            : job.canRetry && !job.canResubmit ? <p className="job-next-step">{job.deliveryHeld
              ? "恢复后将继续处理这次交付，请先确认暂停原因已解除。"
              : "重试会把这项任务重新加入队列。"}</p>
            : job.canSelectCandidate && !job.canRetry && <p className="job-next-step">此记录无法直接选源。</p>)}
        {!stale && (showNext || secondary.length > 0 || canCancel || job.subscriptionId) && <div className="row-actions" role="group" aria-label="下一步操作">
          {inSearch && checkOnly ? <Button variant="outline" disabled={action.busy} onClick={() => void action.run(async () => {
            if (!job.domainTaskId) return null;
            const current = await checkEpisodeSearch([job.domainTaskId]);
            setAccepted(current?.jobId ? { owner: jobId, id: current.jobId } : null);
            setUncertainJob(null);
            void refreshEpisodeViews(queryClient);
            return current;
          }, result => result?.archivedJobIds?.length && !result.jobId ? "原补搜已登记，作业历史已清理" : result ? "已确认补搜接单" : "尚未找到接单记录，可用同一请求再次确认提交")}>查看提交结果</Button>
            : workPending || waitsAutomatically ? null
            : review && !review.record ? <Button variant="default" onClick={() => openEpisodeAction(review.href)}>{review.label}</Button>
            : review?.record ? readRecord
            : waitAction && job.resourceWait?.reason === "source_numbering" ? <Button variant="default" onClick={() => openEpisodeAction(waitAction.href)}>{waitAction.label}</Button>
            : canChooseSource ? <Button variant="default" onClick={() => openEpisodeAction(subscriptionUrl(job, "candidates"))}>选择资源</Button>
            : job.canSearchGap && job.domainTaskId ? <Button variant={job.resourceWait?.nextSearchAt ? "ghost" : "default"} disabled={action.busy} onClick={() => void action.run(async () => {
              try {
                const accepted = await queueEpisodeSearch([job.domainTaskId!]);
                setAccepted(accepted.jobId ? { owner: jobId, id: accepted.jobId } : null);
                return accepted;
              } catch (error) {
                if (error instanceof Error && error.cause) setUncertainJob(jobId);
                throw error;
              } finally {
                void refreshEpisodeViews(queryClient);
              }
            }, result => result.archivedJobIds?.length && !result.jobId ? "原补搜已登记，作业历史已清理" : "补搜已登记")}>{action.busy ? "正在提交…" : "补搜本集"}</Button>
            : job.canRetry && !review ? <Button variant="default" disabled={action.busy}
              onClick={() => requestJobRetry(job, confirmation.ask, () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`))}>
              {action.busy ? "正在提交…" : jobRetryLabel(job)}
            </Button> : null}
          <JobSecondaryActions key={JSON.stringify([location.key, job.id, canCancel])}
            cancel={canCancel && job.id === jobId ? () => {
              const cached = queryClient.getQueryData<JobDetail>(["job", jobId]);
              if (cached?.id !== job.id || !cached.canCancel || episodeReviewAction(cached)) return;
              void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`);
            } : undefined}
            jobTitle={job.title || "当前任务"} items={secondary} busy={action.busy}/>
          {job.subscriptionId && <JobSubscriptionLink job={job} />}
        </div>}
        {prior && priorFor === job.id && job.domainTaskId && <PriorFileRecord key={job.id} taskId={job.domainTaskId} />}
        {job.transferState && <details className="transfer-status panel secondary-details" onToggle={event => setFactsFor(event.currentTarget.open ? job.id : "")}>
          <summary>{historicalTransfer ? "历史转存记录" : (job.transferLabel || (job.transferType === "ed2k" || job.transferType === "magnet" ? "115 离线下载" : "转存")) + "详情"}<span className="disclosure-meta">{!historicalTransfer && transferStateLabel(job.transferState)}</span></summary>
          {factsFor === job.id && !showRecord && job.watchReason !== "no_selectable_source" && <TransferFacts jobId={job.id} readOnly={prior} parentUpdatedAt={detail.dataUpdatedAt} />}
          <div className="detail-grid">
            {historicalTransfer && <><span>本地流程记录</span><strong>{transferStateLabel(job.transferState)}</strong></>}
            <span>上次记录的 115 状态</span><strong>{historicalTransfer && !job.providerState ? "未记录" : providerStateLabel(job.providerState)}</strong>
            {job.providerCode && <><span>115 返回码</span><strong>{job.providerCode}</strong></>}
            {!historicalTransfer && job.providerReceiveId && !showRecord && <><span>接收任务</span><strong>{job.providerReceiveId}</strong></>}
            {!historicalTransfer && job.providerProgress != null && <><span>处理进度</span><strong>{job.providerProgress}%</strong></>}
            {!historicalTransfer && (job.transferUrl || job.shareUrl) && <><span>{job.transferType === "ed2k" ? "电驴地址" : job.transferType === "magnet" ? "磁力地址" : "转存地址"}</span><strong className="break-all">{job.transferUrl || job.shareUrl}</strong></>}
            {!historicalTransfer && job.transferType === "share" && job.accessCode && <><span>访问码</span><strong>{job.accessCode}</strong></>}
            {/* 这几项都可能没有值，写成「未选择 / — / 单集转存」只是把空行占满，
                读的人还得先分辨哪几行是真的。没有就不占地方。 */}
            {!historicalTransfer && job.targetDir && !showRecord && <><span>临时目录</span><strong>{job.targetDir}</strong></>}
            {!historicalTransfer && job.elapsedSeconds != null && <><span>已等待</span><strong>{formatDuration(job.elapsedSeconds)}</strong></>}
            {!historicalTransfer && job.nextCheckAt && !providerIsProcessing && !showRecord && <><span>下次检查</span><strong>{dateTimeLabel(job.nextCheckAt)}</strong></>}
            {job.lastReceiveCheckedAt && !showRecord && <><span>上次核对</span><strong>{dateTimeLabel(job.lastReceiveCheckedAt)}</strong></>}
            {job.sharedTransfer && <><span>共享季包</span><strong>{`${job.relatedEpisodeCount || 0} 集共用一次转存`}</strong></>}
          </div>
        </details>}
        {(semantics?.deliveryAt || deliveryNote) && <CardSection>
          <div className="panel-head"><h3>交付依据</h3></div>
          <div className="detail-grid">
            {semantics?.deliveryAt && <><span>交付时间</span><strong>{dateTimeLabel(semantics.deliveryAt)}</strong></>}
            {deliveryNote && <><span>交付说明</span><strong>{deliveryNote}</strong></>}
          </div>
        </CardSection>}
        {job.kind === "media_pipeline" && <PipelineSteps current={job.pipelineState || undefined} completionPolicy={job.completionPolicy} assetDeliveryStatus={job.assetDeliveryStatus} />}
        {originalTransfer && <Button asChild variant="outline"><Link to={`/jobs/${encodeURIComponent(originalTransfer.id)}`}>{originalTransfer.title}</Link></Button>}
        {logWindow.query && <Button asChild variant="outline"><Link className="job-log-link" to={`/manage?${logWindow.query}`}>查看同期运行日志</Link></Button>}
        <DiagnosticDetails key={`${job.id}:${originalTransferReview}`} url={diagnosticUrl} showOriginalTransfer={originalTransferReview || prior} />
        <details className="secondary-details job-run-details">
          <summary>执行记录与任务信息{Boolean(job.events?.length) && <span className="disclosure-meta">{job.events?.length} 条</span>}</summary>
          {logWindow.note && <p className="muted">{logWindow.note}</p>}
          {job.episodeOutput && <p>整理编号：{episodeOutputLabel(job.episodeOutput)}</p>}
          {lastSearch && <p className="muted">上次补搜：{episodeWorkLabel(lastSearch)}</p>}
          <div className="timeline-head">
            <h3>执行时间线</h3>
          </div>
          <ol className="timeline">
            {(job.events || []).map((event) => (
              <li key={event.id}>
                <strong>{pipelineEventLabel(event.stage, event.toState)}</strong>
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

function BackLink({authorized = false}: {authorized?: boolean} = {}) {
  const { state, search: locationSearch } = useLocation();
  const {jobId = ""} = useParams();
  const scope = useFileReviewSession();
  const origin = state?.fileReceiptOrigin;
  const verified = useVerifiedFileReceipt(authorized && origin?.receipt?.jobId === jobId ? origin.receipt : null).verified;
  if (verified && verified.source !== jobId)
    return <DetailBackLink to={jobDetailUrl(verified.source)} state={{fileReviewSourceReturn: {receipt:verified, parent:origin.parent}}}>返回原任务</DetailBackLink>;
  if (verified && verified.source === jobId) return <FileReviewSourceReturn value={origin} jobId={jobId} scope={scope}/>;
  if (origin) return <DetailBackLink to="/jobs">返回任务中心</DetailBackLink>;
  const sourceVisit = state?.fileReviewSourceReturn;
  if (sourceVisit) return authorized ? <FileReviewSourceReturn value={sourceVisit} jobId={jobId} scope={scope}/> : <DetailBackLink to="/jobs">返回任务中心</DetailBackLink>;
  const inbox = readInboxReturn(state?.inboxReturn, jobId);
  if (inbox) return <DetailBackLink to={inbox.inboxPath+(inbox.search ? "?"+inbox.search : "")} state={{reviewFocus:inbox.originId,reviewFocusExact:true}}>返回待办</DetailBackLink>;
  const gaps = gapOriginUrl(new URLSearchParams(locationSearch), state?.gapSearch);
  if (gaps) {
    return <DetailBackLink to={gaps} state={state?.rowAnchor ? {rowAnchor:state.rowAnchor} : undefined}>返回缺集管理</DetailBackLink>;
  }
  if (typeof state?.subscriptionBack === "string" && /^\/subscriptions\/[^/]/.test(state.subscriptionBack)) {
    return <DetailBackLink to={state.subscriptionBack} state={{ ...state.subscriptionParentState, taskOriginKey: state.taskOriginKey }}>返回订阅</DetailBackLink>;
  }
  return <DetailBackLink to={jobReturnUrl(state)} state={state?.rowAnchor ? { rowAnchor: state.rowAnchor } : undefined}>返回任务中心</DetailBackLink>;
}


function FileReviewSourceReturn({value, jobId, scope}: {value: {receipt?: unknown; parent?: Record<string, unknown>}; jobId:string; scope: string | null}) {
  const proof = useVerifiedFileReceipt(value.receipt);
  const receipt = proof.verified;
  if (!scope || receipt?.scope !== scope || receipt.source !== jobId) return <DetailBackLink to="/jobs">返回任务中心</DetailBackLink>;
  const parent = value.parent as { subscriptionBack?: string; subscriptionParentState?: Record<string,unknown>; fileReviewEntryBack?: {scope?:string; url?:string; state?:Record<string,unknown>}; gapSearch?:string; inboxReturn?:unknown } | undefined;
  const sourceSub = `/subscriptions/${encodeURIComponent(receipt.subscriptionId)}?episode=${receipt.season}x${receipt.episode}`;
  const inbox = readInboxReturn(parent?.inboxReturn, jobId);
  if (inbox) return <DetailBackLink to={inbox.inboxPath+(inbox.search ? "?" + inbox.search : "")} state={{reviewFocus:inbox.originId, reviewFocusExact:true}}>返回待办</DetailBackLink>;
  const entry = parent?.fileReviewEntryBack;
  if (entry && entry.scope === scope && typeof entry.url === "string" && /^\/subscriptions\/[a-zA-Z0-9%_-]+(?:\?|$)/.test(entry.url) && entry.url !== sourceSub) return <>
    <DetailBackLink to={sourceSub}>返回订阅</DetailBackLink>
    <DetailBackLink to={entry.url} state={entry.state}>返回操作入口</DetailBackLink>
  </>;
  const back = parent?.subscriptionBack;
  return <DetailBackLink to={typeof back === "string" && back.startsWith(sourceSub.split("?")[0] + "?") ? back : sourceSub}
    state={parent?.subscriptionParentState}>返回订阅</DetailBackLink>;
}

function JobSecondaryActions({items, cancel, jobTitle, busy}: {
  items: HeaderAction[]; cancel?: () => void; jobTitle: string; busy: boolean;
}) {
  const confirmation = useConfirm();
  const actions = cancel ? [...items, {
    key:"cancel", label:"安全取消", disabled:busy, onSelect:() => confirmation.ask({
      title:"取消这项任务？", message:jobTitle, confirmLabel:"确认取消任务", onConfirm:cancel,
    }),
  }] : items;
  return <><SecondaryActions items={actions}/>{cancel && confirmation.element}</>;
}

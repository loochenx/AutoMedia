import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, RefreshCw } from "lucide-react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, post, safeExternalUrl } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import { PipelineSteps, childTypeLabel, formatDuration, formatTime, subscriptionUrl } from "./jobParts";
import type { JobDetail } from "../types";
import { pipelineStageLabel, providerStateLabel, transferStateLabel } from "../uiLabels";

export function JobDetailPage() {
  const { jobId = "" } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const detail = useQuery({
    queryKey: ["job", jobId],
    queryFn: () => api<JobDetail>(`/api/v1/jobs/${encodeURIComponent(jobId)}`),
    enabled: Boolean(jobId),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      ]);
      return result;
    }, path.endsWith("/cancel") ? "已请求安全取消" : "已从当前失败阶段重新进入队列");
  };

  if (detail.isLoading) return <><BackLink /><Loading /></>;
  if (detail.error) return <><BackLink /><ErrorState error={detail.error} /></>;
  if (!detail.data) return <><BackLink /><Empty>任务不存在或已被清理</Empty></>;

  const job = detail.data;
  // 事件流说的是「这个作业走到哪一步」，运行日志说的是「当时机器在喊什么」。
  // 两边过去各是一个入口，没人说得清该看哪个；现在从这里带着时间窗跳过去，
  // 关系就写在路径上了。还在跑的作业没有终点，只给起点。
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
          <Status value={job.state} label={stateLabel(job.state)} />
          {/* 媒体任务下面就跟着步骤条，阶段名在那儿写得更清楚；只有没有步骤条的
              系统作业才需要标题下面这一行来交代自己走到哪了。 */}
          {job.kind !== "media_pipeline" && <strong>{pipelineStageLabel(job.stage)}</strong>}
          <p>{job.functionLabel || "系统作业"}</p>
        </div>
        {job.error && (
          <section className="failure-panel" role="alert">
            <p className="failure-message">{job.error.message || "作业执行失败"}</p>
            {job.error.code && <p className="failure-code">错误标识 {job.error.code}</p>}
          </section>
        )}
        {job.transferState && <section className="transfer-status panel">
          <div className="panel-head"><h3>{job.transferLabel || (job.transferType === "ed2k" || job.transferType === "magnet" ? "115 离线下载" : "转存")}状态</h3><Status value={job.transferState} label={transferStateLabel(job.transferState)} /></div>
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
            {job.nextCheckAt && <><span>下次检查</span><strong>{formatTime(job.nextCheckAt)}</strong></>}
            {job.sharedTransfer && <><span>共享季包</span><strong>{`${job.relatedEpisodeCount || 0} 集共用一次转存`}</strong></>}
          </div>
        </section>}
        {job.kind === "media_pipeline" && <PipelineSteps current={job.pipelineState || undefined} />}
        <div className="timeline-head">
          <h3>执行时间线</h3>
          {windowStart && (
            <Link className="button-link" to={`/jobs?${logWindow}`}>查看这段时间的日志</Link>
          )}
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
              <time>{formatTime(event.createdAt)}</time>
            </li>
          ))}
        </ol>
        {!!job.children?.length && <><h3>阻塞子项</h3><div className="list">{job.children.map((child) => <div className="list-row" key={child.id}><strong>{child.title}</strong><span>{childTypeLabel(child.type)}</span></div>)}</div></>}
        <div className="button-row">
          {job.canRetry && (
            <button className="primary" disabled={action.busy} onClick={() => {
              const retry = () => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`);
              if (!job.canResubmit) {
                retry();
                return;
              }
              confirmation.ask({
                title: "重新提交转存",
                message: "将先检查原转存；确认没有任务和文件后，只重新提交一次共享转存。",
                confirmLabel: "重新提交",
                danger: false,
                onConfirm: retry,
              });
            }}><RefreshCw size={16} />{job.canResubmit ? "重新提交转存" : "从失败阶段重试"}</button>
          )}
          {job.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`)}><Pause size={16} />安全取消</button>}
          {job.subscriptionId && job.canSelectCandidate && <button className="primary" onClick={() => navigate(subscriptionUrl(job, { candidates: true }))}>选源</button>}
          {job.module === "media" && job.subscriptionId && <button className="primary" onClick={() => navigate(subscriptionUrl(job))}>查看订阅</button>}
        </div>
      </div>
    </>
  );
}

function BackLink() {
  return <DetailBackLink to="/jobs">返回任务中心</DetailBackLink>;
}
